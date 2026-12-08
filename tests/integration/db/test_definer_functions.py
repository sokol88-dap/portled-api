"""SECURITY DEFINER functions, found in the catalog so new ones fail until named."""

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from src.auth import repository
from src.auth.identity import AuthenticatedIdentity
from src.auth.service import user_for
from src.common.ids import new_id
from src.db.uow import UnitOfWork

ISSUER = "https://identity.example/realms/portled"

# A NULL ACL means the defaults, which include PUBLIC (grantee 0).
DEFINER_FUNCTIONS = text(
    """
    SELECT oid::regprocedure::text,
           proowner::regrole::text,
           proconfig,
           ARRAY(SELECT CASE grantee WHEN 0 THEN 'PUBLIC' ELSE grantee::regrole::text END
                   FROM aclexplode(coalesce(proacl, acldefault('f', proowner)))
                  WHERE privilege_type = 'EXECUTE' AND grantee <> proowner
                  ORDER BY 1)
      FROM pg_proc
     WHERE pronamespace = 'portled'::regnamespace AND prosecdef
    """
)


@dataclass(frozen=True, slots=True)
class Hardening:
    owner: str
    settings: list[str]
    executors: list[str]


def auth_lookup(caller: str) -> Hardening:
    return Hardening(
        owner="portled_auth_lookup",
        settings=["search_path=pg_catalog, portled"],
        executors=[caller],
    )


async def test_every_definer_function_is_hardened(api_engine: AsyncEngine) -> None:
    async with api_engine.connect() as connection:
        functions = {
            signature: Hardening(owner, settings, executors)
            for signature, owner, settings, executors in await connection.execute(
                DEFINER_FUNCTIONS
            )
        }

    assert functions == {
        "portled.auth_find_identity(text,text)": auth_lookup("portled_api"),
        "portled.auth_list_users()": auth_lookup("portled_migrator"),
    }


async def test_auth_list_users_returns_identities_and_statuses(
    api_engine: AsyncEngine,
) -> None:
    async with api_engine.connect() as connection:
        result = await connection.scalar(
            text("SELECT pg_get_function_result('portled.auth_list_users'::regproc)")
        )

    assert result == (
        "TABLE(user_id uuid, identity_issuer text, identity_subject text,"
        " legacy_login text, status text, created_at timestamp with time zone,"
        " disabled_at timestamp with time zone)"
    )


async def test_auth_find_identity_matches_only_the_exact_issuer_and_subject(
    api_uow: UnitOfWork,
) -> None:
    """It can't be used to list users: no pattern, prefix or case matches."""
    subject = f"Alice-{new_id()}"
    alice = await user_for(
        api_uow,
        AuthenticatedIdentity(
            ISSUER, subject, frozenset({"portled-user"}), "portled-swagger"
        ),
    )
    candidates = [
        (ISSUER, subject),
        (ISSUER, subject.lower()),
        (ISSUER, f"{subject[:-1]}_"),
        (ISSUER, f"{subject[:6]}%"),
        (f"{ISSUER}/", subject),
        (ISSUER.upper(), subject),
    ]

    async with api_uow.system_transaction() as session:
        found = [
            await repository.find_user(session, issuer, candidate)
            for issuer, candidate in candidates
        ]

    assert [user and user.user_id for user in found] == [alice] + [None] * 5


async def test_the_lookup_role_can_neither_create_objects_nor_read_whole_tables(
    api_engine: AsyncEngine,
) -> None:
    async with api_engine.connect() as connection:
        privileges = (
            await connection.execute(
                text(
                    "SELECT has_schema_privilege('portled_auth_lookup', 'portled', 'CREATE'),"
                    " has_table_privilege('portled_auth_lookup', 'portled.users', 'SELECT'),"
                    " has_table_privilege("
                    "   'portled_auth_lookup', 'portled.owner_settings', 'SELECT')"
                )
            )
        ).one()

    assert tuple(privileges) == (False, False, False)

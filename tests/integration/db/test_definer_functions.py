"""SECURITY DEFINER functions (docs/data-model.md#security-definer-functions).

The hardening test finds the functions in the catalog, so one that a later
migration adds fails the test until the expectation names it.
"""

from dataclasses import dataclass

from sqlalchemy import Engine, text

from src.auth import repository
from src.auth.identity import AuthenticatedIdentity
from src.auth.service import user_for
from src.common.ids import new_id
from src.db.uow import UnitOfWork

ISSUER = "https://identity.example/realms/portled"

# Each function by its full signature, so an overload is a function of its own.
# EXECUTE as the ACL grants it. A NULL ACL means the defaults, which include
# PUBLIC, so it is expanded rather than read as "no grants". Grantee 0 is PUBLIC.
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
    """What data-model.md requires of an ``auth_*`` function that ``caller`` calls."""
    return Hardening(
        owner="portled_auth_lookup",
        settings=["search_path=pg_catalog, portled"],
        executors=[caller],
    )


def test_every_definer_function_is_hardened(api_engine: Engine) -> None:
    with api_engine.connect() as connection:
        functions = {
            signature: Hardening(owner, settings, executors)
            for signature, owner, settings, executors in connection.execute(
                DEFINER_FUNCTIONS
            )
        }

    assert functions == {
        "portled.auth_find_identity(text,text)": auth_lookup("portled_api"),
        "portled.auth_list_users()": auth_lookup("portled_migrator"),
    }


def test_auth_list_users_returns_identities_and_statuses(api_engine: Engine) -> None:
    with api_engine.connect() as connection:
        result = connection.scalar(
            text("SELECT pg_get_function_result('portled.auth_list_users'::regproc)")
        )

    assert result == (
        "TABLE(user_id uuid, identity_issuer text, identity_subject text,"
        " legacy_login text, status text, created_at timestamp with time zone,"
        " disabled_at timestamp with time zone)"
    )


def test_auth_find_identity_matches_only_the_exact_issuer_and_subject(
    api_uow: UnitOfWork,
) -> None:
    """It can't be used to list users: no pattern, prefix or case matches."""
    subject = f"Alice-{new_id()}"
    alice = user_for(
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

    with api_uow.system_transaction() as session:
        found = [
            repository.find_user(session, issuer, candidate)
            for issuer, candidate in candidates
        ]

    assert [user and user.user_id for user in found] == [alice] + [None] * 5


def test_the_lookup_role_can_neither_create_objects_nor_read_whole_tables(
    api_engine: Engine,
) -> None:
    with api_engine.connect() as connection:
        privileges = connection.execute(
            text(
                "SELECT has_schema_privilege('portled_auth_lookup', 'portled', 'CREATE'),"
                " has_table_privilege('portled_auth_lookup', 'portled.users', 'SELECT'),"
                " has_table_privilege("
                "   'portled_auth_lookup', 'portled.owner_settings', 'SELECT')"
            )
        ).one()

    assert tuple(privileges) == (False, False, False)

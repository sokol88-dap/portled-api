"""SECURITY DEFINER functions (docs/data-model.md#security-definer-functions).

The hardening test finds the functions in the catalog, so one that a later
migration adds fails the test until the expectation names it.
"""

import secrets
from dataclasses import dataclass

from sqlalchemy import Engine, text

from src.auth import repository
from src.auth.service import create_user
from src.catalog.core.settings import OwnerSettings
from src.db.uow import UnitOfWork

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
        "portled.auth_find_login(text)": auth_lookup("portled_api"),
        "portled.auth_list_users()": auth_lookup("portled_migrator"),
        "portled.auth_resolve_session(bytea,timestamp with time zone,interval)": (
            auth_lookup("portled_api")
        ),
        "portled.auth_resolve_token(bytea,timestamp with time zone)": auth_lookup(
            "portled_api"
        ),
    }


def test_auth_list_users_returns_no_password_hash(api_engine: Engine) -> None:
    with api_engine.connect() as connection:
        result = connection.scalar(
            text("SELECT pg_get_function_result('portled.auth_list_users'::regproc)")
        )

    assert result == (
        "TABLE(login text, status text, created_at timestamp with time zone,"
        " disabled_at timestamp with time zone)"
    )


def test_auth_find_login_matches_only_the_exact_normalized_login(
    api_uow: UnitOfWork,
) -> None:
    login = f"alice-{secrets.token_hex(4)}"
    alice = create_user(api_uow, login, "s3cret", OwnerSettings())

    with api_uow.system_transaction() as session:
        found = [
            repository.find_user_id(session, candidate)
            for candidate in (login, login.upper(), f"{login[:-1]}_", f"{login[:6]}%")
        ]

    assert found == [alice, None, None, None]


def test_the_lookup_role_can_neither_create_objects_nor_read_whole_tables(
    api_engine: Engine,
) -> None:
    with api_engine.connect() as connection:
        privileges = connection.execute(
            text(
                "SELECT has_schema_privilege('portled_auth_lookup', 'portled', 'CREATE'),"
                " has_table_privilege('portled_auth_lookup', 'portled.users', 'SELECT'),"
                " has_table_privilege('portled_auth_lookup', 'portled.sessions', 'SELECT'),"
                " has_table_privilege('portled_auth_lookup', 'portled.api_tokens', 'SELECT')"
            )
        ).one()

    assert tuple(privileges) == (False, False, False, False)

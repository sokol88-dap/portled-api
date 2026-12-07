"""Roles, ownership and table grants (docs/data-model.md#roles-bootstrap-and-grants)."""

from typing import TYPE_CHECKING

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

if TYPE_CHECKING:
    from conftest import WorkerDatabase

# The role an engine signs in as, read through that engine. Any role can read
# pg_roles, so the runtime roles can see their own attributes.
SIGNED_IN_ROLE = text(
    "SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
)


async def signed_in_role(engine: AsyncEngine) -> tuple[object, ...]:
    """The row as the database returned it. The test asserts the exact values,
    including that each flag is ``False`` and not ``NULL``."""
    async with engine.connect() as connection:
        return tuple((await connection.execute(SIGNED_IN_ROLE)).one())


async def test_runtime_roles_are_not_privileged(
    api_engine: AsyncEngine, worker_engine: AsyncEngine
) -> None:
    roles = [await signed_in_role(api_engine), await signed_in_role(worker_engine)]

    assert roles == [
        ("portled_api", False, False),
        ("portled_worker", False, False),
    ]


async def test_the_migrator_owns_schema_portled(api_engine: AsyncEngine) -> None:
    async with api_engine.connect() as connection:
        owner = await connection.scalar(
            text(
                "SELECT nspowner::regrole::text FROM pg_namespace WHERE nspname = 'portled'"
            )
        )

    assert owner == "portled_migrator"


# The grants of the role an engine signs in as. role_table_grants shows only the
# grants of enabled roles, so each runtime role is checked through its own engine.
TABLE_GRANTS = text(
    """
    SELECT table_schema || '.' || table_name,
           string_agg(privilege_type, ', ' ORDER BY privilege_type)
      FROM information_schema.role_table_grants
     WHERE grantee = current_user
     GROUP BY table_schema, table_name
    """
)


async def table_grants(engine: AsyncEngine) -> dict[str, str]:
    async with engine.connect() as connection:
        return {
            table: privileges
            for table, privileges in await connection.execute(TABLE_GRANTS)
        }


async def test_the_api_has_exactly_the_documented_table_grants(
    api_engine: AsyncEngine,
) -> None:
    assert await table_grants(api_engine) == {
        "portled.ref_countries": "SELECT",
        "portled.ref_currencies": "SELECT",
        "portled.users": "INSERT, SELECT, UPDATE",
        "portled.owner_settings": "INSERT, SELECT, UPDATE",
        "portled.institutions": "INSERT, SELECT, UPDATE",
        "portled.accounts": "INSERT, SELECT, UPDATE",
        "portled.account_currencies": "INSERT, SELECT, UPDATE",
        "portled.assets": "INSERT, SELECT, UPDATE",
        "portled.asset_identifiers": "DELETE, INSERT, SELECT, UPDATE",
        "portled.deposit_terms": "INSERT, SELECT, UPDATE",
        "portled.deposit_expected_payments": "DELETE, INSERT, SELECT",
        "public.alembic_version": "SELECT",
    }


async def test_the_worker_has_exactly_the_documented_table_grants(
    worker_engine: AsyncEngine,
) -> None:
    assert await table_grants(worker_engine) == {
        "portled.ref_countries": "SELECT",
        "portled.ref_currencies": "SELECT",
        "portled.institutions": "SELECT",
        "portled.accounts": "SELECT",
        "portled.account_currencies": "SELECT",
        "portled.assets": "SELECT",
        "portled.asset_identifiers": "SELECT",
        "portled.deposit_terms": "SELECT",
        "portled.deposit_expected_payments": "SELECT",
    }


async def test_keycloak_and_portled_cannot_reach_each_others_database(
    api_engine: AsyncEngine, worker_database: WorkerDatabase
) -> None:
    """One server, two independent databases, each with roles of its own
    (docs/operations.md#identity-provider)."""
    portled_roles = ["portled_migrator", "portled_api", "portled_worker"]
    async with api_engine.connect() as connection:
        reach = {
            (role, database): await connection.scalar(
                text("SELECT has_database_privilege(:role, :database, 'CONNECT')"),
                {"role": role, "database": database},
            )
            for role, database in [
                *((role, "keycloak") for role in portled_roles),
                ("keycloak", worker_database.name),
                ("keycloak", "keycloak"),
            ]
        }
        keycloak = (
            await connection.execute(
                text(
                    "SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb"
                    " FROM pg_roles WHERE rolname = 'keycloak'"
                )
            )
        ).one()

    assert reach == {
        **{(role, "keycloak"): False for role in portled_roles},
        ("keycloak", worker_database.name): False,
        ("keycloak", "keycloak"): True,
    }
    assert tuple(keycloak) == (False, False, False, False)

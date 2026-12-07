"""Every private table is isolated by owner (docs/data-model.md#row-level-security).

The test finds private tables in the catalog, as every table with an ``owner_id``
column, so a table that a later migration adds is checked without editing it.
"""

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

TABLES_WITH_AN_OWNER_ID = text(
    """
    SELECT attrelid::regclass::text
      FROM pg_attribute JOIN pg_class ON pg_class.oid = attrelid
     WHERE attname = 'owner_id' AND NOT attisdropped AND relkind IN ('r', 'p')
    """
)

ROW_SECURITY = text(
    "SELECT relrowsecurity, relforcerowsecurity FROM pg_class"
    " WHERE oid = CAST(:table AS regclass)"
)

# Permissive policies are combined with OR, so any one of them that reaches the
# runtime roles decides what they can see. PUBLIC is spelled "public" here.
POLICIES_FOR_RUNTIME_ROLES = text(
    """
    SELECT policyname, cmd, roles::text[], qual, with_check
      FROM pg_policies
     WHERE format('%I.%I', schemaname, tablename) = :table
       AND permissive = 'PERMISSIVE'
       AND roles && ARRAY['public', 'portled_api', 'portled_worker']::name[]
     ORDER BY policyname
    """
)


@dataclass(frozen=True, slots=True)
class Isolation:
    row_security: bool
    forced: bool
    policies_for_runtime_roles: list[tuple[object, ...]]


def owner_isolation(owner_column: str) -> Isolation:
    """What ``enable_owner_rls`` gives a table whose owner is in ``owner_column``."""
    rule = f"({owner_column} = portled.current_owner_id())"
    return Isolation(
        row_security=True,
        forced=True,
        policies_for_runtime_roles=[("owner_isolation", "ALL", ["public"], rule, rule)],
    )


async def isolation_of(connection: AsyncConnection, table: str) -> Isolation:
    row_security, forced = (
        await connection.execute(ROW_SECURITY, {"table": table})
    ).one()
    policies = await connection.execute(POLICIES_FOR_RUNTIME_ROLES, {"table": table})
    return Isolation(row_security, forced, [tuple(policy) for policy in policies])


async def test_every_table_with_an_owner_id_is_isolated(
    api_engine: AsyncEngine,
) -> None:
    async with api_engine.connect() as connection:
        tables = list(await connection.scalars(TABLES_WITH_AN_OWNER_ID))
        isolation = {table: await isolation_of(connection, table) for table in tables}

    assert "portled.owner_settings" in isolation
    assert isolation == dict.fromkeys(isolation, owner_isolation("owner_id"))


async def test_the_users_policy_compares_id(api_engine: AsyncEngine) -> None:
    async with api_engine.connect() as connection:
        isolation = await isolation_of(connection, "portled.users")

    assert isolation == owner_isolation("id")

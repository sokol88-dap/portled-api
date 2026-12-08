"""Roles, ownership and the grant matrix."""

from typing import TYPE_CHECKING

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from src.catalog.tables import accounts
from src.db.uow import UnitOfWork
from src.ledger.tables import lots, operations

if TYPE_CHECKING:
    from conftest import MakeLedger, WorkerDatabase

SIGNED_IN_ROLE = text(
    "SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
)


async def signed_in_role(engine: AsyncEngine) -> tuple[object, ...]:
    """Exact values, so a flag must be ``False``, not ``NULL``."""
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


# Effective privileges, so a grant through PUBLIC or an inherited role counts too.
# A column is listed only for a privilege its table doesn't give as a whole.
PRIVILEGES = text(
    """
    WITH relations AS (
        SELECT pg_class.oid, relkind, format('%I.%I', nspname, relname) AS name
          FROM pg_class JOIN pg_namespace ON pg_namespace.oid = relnamespace
         WHERE nspname IN ('portled', 'public')
           AND relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
    )
    SELECT name, string_agg(privilege, ', ' ORDER BY privilege)
      FROM (SELECT nspname::text, privilege
              FROM pg_namespace, unnest(ARRAY['USAGE', 'CREATE']) AS privilege
             WHERE nspname IN ('portled', 'public')
               AND has_schema_privilege(oid, privilege)
            UNION ALL
            SELECT name, privilege
              FROM relations,
                   unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE',
                                'REFERENCES', 'TRIGGER', 'MAINTAIN']) AS privilege
             WHERE relkind <> 'S' AND has_table_privilege(oid, privilege)
            UNION ALL
            SELECT name, privilege
              FROM relations, unnest(ARRAY['USAGE', 'SELECT', 'UPDATE']) AS privilege
             WHERE relkind = 'S' AND has_sequence_privilege(oid, privilege)
            UNION ALL
            SELECT format('%s.%I', name, attname), privilege
              FROM relations
              JOIN pg_attribute
                ON attrelid = relations.oid AND attnum > 0 AND NOT attisdropped,
                   unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'REFERENCES']) AS privilege
             WHERE relkind <> 'S'
               AND has_column_privilege(relations.oid, attnum, privilege)
               AND NOT has_table_privilege(relations.oid, privilege)
            UNION ALL
            SELECT format('%I.%I(%s)', nspname, proname, oidvectortypes(proargtypes)),
                   'EXECUTE'
              FROM pg_proc JOIN pg_namespace ON pg_namespace.oid = pronamespace
             WHERE nspname IN ('portled', 'public')
               AND has_function_privilege(pg_proc.oid, 'EXECUTE')
           ) AS effective (name, privilege)
     GROUP BY name
    """
)


async def privileges(engine: AsyncEngine) -> dict[str, str]:
    """Schemas, tables, columns, sequences and functions, each by its own name."""
    async with engine.connect() as connection:
        return {name: granted for name, granted in await connection.execute(PRIVILEGES)}


async def test_the_api_has_exactly_the_documented_privileges(
    api_engine: AsyncEngine,
) -> None:
    assert await privileges(api_engine) == {
        "portled": "USAGE",
        "public": "USAGE",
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
        "portled.operations": "INSERT, SELECT",
        "portled.operations.type": "UPDATE",
        "portled.operations.current_revision": "UPDATE",
        "portled.operations.status": "UPDATE",
        "portled.operations.occurred_on": "UPDATE",
        "portled.operation_revisions": "INSERT, SELECT",
        "portled.movements": "INSERT, SELECT",
        "portled.movements.is_current": "UPDATE",
        "portled.operation_components": "INSERT, SELECT",
        "portled.operation_links": "INSERT, SELECT",
        "portled.operation_sources": "INSERT, SELECT",
        "portled.lots": "INSERT, SELECT",
        "portled.lots.cost_amount": "UPDATE",
        "portled.lots.cost_currency": "UPDATE",
        "portled.lots.fee_amount": "UPDATE",
        "portled.lots.cost_status": "UPDATE",
        "portled.lot_allocations": "INSERT, SELECT",
        "portled.balance_snapshots": "INSERT, SELECT",
        "portled.quotes": "INSERT, SELECT",
        "portled.idempotency_keys": "INSERT, SELECT, UPDATE",
        "public.alembic_version": "SELECT",
        "portled.current_owner_id()": "EXECUTE",
        "portled.auth_find_identity(text, text)": "EXECUTE",
    }


async def test_the_worker_has_exactly_the_documented_privileges(
    worker_engine: AsyncEngine,
) -> None:
    assert await privileges(worker_engine) == {
        "portled": "USAGE",
        "public": "USAGE",
        "portled.ref_countries": "SELECT",
        "portled.ref_currencies": "SELECT",
        "portled.institutions": "SELECT",
        "portled.accounts": "SELECT",
        "portled.account_currencies": "SELECT",
        "portled.assets": "SELECT",
        "portled.asset_identifiers": "SELECT",
        "portled.deposit_terms": "SELECT",
        "portled.deposit_expected_payments": "SELECT",
        "portled.operations": "SELECT",
        "portled.operation_revisions": "SELECT",
        "portled.movements": "SELECT",
        "portled.operation_components": "SELECT",
        "portled.operation_links": "SELECT",
        "portled.operation_sources": "SELECT",
        "portled.lots": "SELECT",
        "portled.lot_allocations": "SELECT",
        "portled.balance_snapshots": "SELECT",
        "portled.quotes": "SELECT",
        "portled.current_owner_id()": "EXECUTE",
    }


async def test_the_api_can_lock_ledger_rows_in_the_lock_order(
    api_uow: UnitOfWork, make_ledger: MakeLedger
) -> None:
    """``FOR NO KEY UPDATE`` needs UPDATE on at least one column of the table."""
    alice = await make_ledger("alice")

    async with api_uow.owner_transaction(alice.owner) as session:
        locked = [
            await session.scalar(
                select(table.c.id)
                .where(table.c.id == row)
                .with_for_update(key_share=True)
            )
            for table, row in (
                (operations, alice.transfer),
                (accounts, alice.sender),
                (lots, alice.lot),
            )
        ]

    assert locked == [alice.transfer, alice.sender, alice.lot]


async def test_keycloak_and_portled_cannot_reach_each_others_database(
    api_engine: AsyncEngine, worker_database: WorkerDatabase
) -> None:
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

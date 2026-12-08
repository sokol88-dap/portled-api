"""Revision 0011 downgrades, and its upgrade runs again."""

from typing import TYPE_CHECKING

from sqlalchemy import text

from src.db.engine import create_database_engine

if TYPE_CHECKING:
    from conftest import WorkerDatabase

LEDGER_TABLES = {
    "operations",
    "operation_revisions",
    "movements",
    "operation_components",
    "operation_links",
    "operation_sources",
    "lots",
    "lot_allocations",
    "balance_snapshots",
    "quotes",
    "idempotency_keys",
}


async def tables_of(database: WorkerDatabase) -> set[str]:
    engine = create_database_engine(database.settings_for("portled_migrator"))
    try:
        async with engine.connect() as connection:
            return set(
                await connection.scalars(
                    text("SELECT tablename FROM pg_tables WHERE schemaname = 'portled'")
                )
            )
    finally:
        await engine.dispose()


async def test_the_downgrade_undoes_the_revision_and_the_upgrade_redoes_it(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate("0011")
    upgraded = await tables_of(unmigrated_database)

    unmigrated_database.downgrade("0010")
    downgraded = await tables_of(unmigrated_database)
    unmigrated_database.migrate("0011")

    assert LEDGER_TABLES <= upgraded
    assert downgraded == upgraded - LEDGER_TABLES
    assert await tables_of(unmigrated_database) == upgraded

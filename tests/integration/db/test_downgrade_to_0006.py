"""Revision 0007, the catalog's institutions and accounts, has a working downgrade
(docs/data-model.md#migration-conventions)."""

from typing import TYPE_CHECKING

from sqlalchemy import text

from src.db.engine import create_database_engine

if TYPE_CHECKING:
    from conftest import WorkerDatabase

CATALOG_TABLES = {"institutions", "accounts", "account_currencies"}


async def portled_tables(database: WorkerDatabase) -> set[str]:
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


async def test_the_downgrade_drops_the_catalog_tables_and_the_upgrade_restores_them(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate()

    unmigrated_database.downgrade("0006")
    downgraded = await portled_tables(unmigrated_database)
    unmigrated_database.migrate()

    assert downgraded.isdisjoint(CATALOG_TABLES)
    assert CATALOG_TABLES <= await portled_tables(unmigrated_database)

"""Revision 0017 downgrades, and its upgrade runs again."""

from typing import TYPE_CHECKING

from sqlalchemy import text

from src.db.engine import create_database_engine

if TYPE_CHECKING:
    from conftest import WorkerDatabase

IMPORT_TABLES = text(
    "SELECT tablename FROM pg_tables WHERE schemaname = 'portled'"
    " AND tablename IN ('stored_files', 'import_jobs') ORDER BY tablename"
)


async def test_the_downgrade_drops_the_import_tables_and_the_upgrade_adds_them(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate("0017")
    engine = create_database_engine(unmigrated_database.settings_for("portled_api"))
    try:
        async with engine.connect() as connection:
            upgraded = list(await connection.scalars(IMPORT_TABLES))
        unmigrated_database.downgrade("0016")
        async with engine.connect() as connection:
            downgraded = list(await connection.scalars(IMPORT_TABLES))
        unmigrated_database.migrate("0017")
        async with engine.connect() as connection:
            upgraded_again = list(await connection.scalars(IMPORT_TABLES))
    finally:
        await engine.dispose()

    assert upgraded == upgraded_again == ["import_jobs", "stored_files"]
    assert downgraded == []

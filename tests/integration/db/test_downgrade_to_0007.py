"""Revisions 0008 and 0009 have working downgrades."""

from typing import TYPE_CHECKING

from sqlalchemy import text

from src.db.engine import create_database_engine

if TYPE_CHECKING:
    from conftest import WorkerDatabase

ASSET_TABLES = {"assets", "asset_identifiers"}
ACCOUNT_RULES = {"ck_accounts_institution", "ck_accounts_closed_on"}


async def schema_of(database: WorkerDatabase) -> tuple[set[str], set[str], set[str]]:
    engine = create_database_engine(database.settings_for("portled_migrator"))
    try:
        async with engine.connect() as connection:
            tables = await connection.scalars(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'portled'")
            )
            columns = await connection.scalars(
                text(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_schema = 'portled'"
                    " AND table_name = 'account_currencies'"
                )
            )
            checks = await connection.scalars(
                text(
                    "SELECT conname FROM pg_constraint"
                    " WHERE conrelid = 'portled.accounts'::regclass AND contype = 'c'"
                )
            )
            return set(tables), set(columns), set(checks)
    finally:
        await engine.dispose()


async def test_each_downgrade_undoes_its_revision_and_the_upgrade_redoes_it(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate()
    upgraded = await schema_of(unmigrated_database)

    unmigrated_database.downgrade("0008")
    without_assets = await schema_of(unmigrated_database)
    unmigrated_database.downgrade("0007")
    without_account_rules = await schema_of(unmigrated_database)
    unmigrated_database.migrate()

    assert ASSET_TABLES <= upgraded[0]
    assert "id" in upgraded[1]
    assert ACCOUNT_RULES <= upgraded[2]
    assert without_assets[0].isdisjoint(ASSET_TABLES)
    assert without_assets[1:] == upgraded[1:]
    assert "id" not in without_account_rules[1]
    assert without_account_rules[2].isdisjoint(ACCOUNT_RULES)
    assert await schema_of(unmigrated_database) == upgraded

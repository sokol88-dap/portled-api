"""Revision 0012 downgrades, and its upgrade runs again."""

from typing import TYPE_CHECKING

from sqlalchemy import text

from src.db.engine import create_database_engine

if TYPE_CHECKING:
    from conftest import WorkerDatabase


async def account_columns(database: WorkerDatabase) -> set[str]:
    engine = create_database_engine(database.settings_for("portled_migrator"))
    try:
        async with engine.connect() as connection:
            return set(
                await connection.scalars(
                    text(
                        "SELECT column_name FROM information_schema.columns"
                        " WHERE table_schema = 'portled' AND table_name = 'accounts'"
                    )
                )
            )
    finally:
        await engine.dispose()


async def test_the_downgrade_undoes_the_revision_and_the_upgrade_redoes_it(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate("0012")
    upgraded = await account_columns(unmigrated_database)

    unmigrated_database.downgrade("0011")
    downgraded = await account_columns(unmigrated_database)
    unmigrated_database.migrate("0012")

    assert "allow_negative" in upgraded
    assert downgraded == upgraded - {"allow_negative"}
    assert await account_columns(unmigrated_database) == upgraded

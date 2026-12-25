"""Revision 0026 downgrades, and its upgrade runs again."""

from typing import TYPE_CHECKING

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from src.db.engine import create_database_engine

if TYPE_CHECKING:
    from conftest import WorkerDatabase

LISTED_TABLES_INDEXES = text(
    "SELECT indexdef FROM pg_indexes WHERE schemaname = 'portled'"
    " AND tablename IN ('operations', 'import_jobs', 'operation_components')"
    " ORDER BY indexname"
)


async def indexes(engine: AsyncEngine) -> list[str]:
    async with engine.connect() as connection:
        return list(await connection.scalars(LISTED_TABLES_INDEXES))


async def test_the_downgrade_drops_the_list_indexes_and_the_upgrade_runs_again(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate("0025")
    engine = create_database_engine(unmigrated_database.settings_for("portled_api"))
    try:
        at_0025 = await indexes(engine)
        unmigrated_database.migrate("0026")
        upgraded = await indexes(engine)
        unmigrated_database.downgrade("0025")
        downgraded = await indexes(engine)
        unmigrated_database.migrate("0026")
        upgraded_again = await indexes(engine)
    finally:
        await engine.dispose()

    assert downgraded == at_0025
    assert upgraded == upgraded_again
    # One index for each list: PostgreSQL reads it in both directions. The third is
    # for the components of a page's legs.
    assert set(upgraded) - set(at_0025) == {
        (
            "CREATE INDEX ix_operations_owner_id_occurred_on_id"
            " ON portled.operations USING btree (owner_id, occurred_on, id)"
        ),
        (
            "CREATE INDEX ix_import_jobs_owner_id_queued_at_id"
            " ON portled.import_jobs USING btree (owner_id, queued_at, id)"
        ),
        (
            "CREATE INDEX ix_operation_components_owner_id_booked_movement_id"
            " ON portled.operation_components USING btree"
            " (owner_id, booked_movement_id)"
        ),
    }

"""Revision 0018 downgrades, and its upgrade runs again."""

from typing import TYPE_CHECKING

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from src.db.engine import create_database_engine

if TYPE_CHECKING:
    from conftest import WorkerDatabase

QUEUE_OBJECTS = text(
    """
    SELECT 'table ' || tablename FROM pg_tables
     WHERE schemaname = 'portled' AND tablename IN ('job_leases', 'import_attempts')
    UNION ALL
    SELECT 'column ' || attname FROM pg_attribute
     WHERE attrelid = 'portled.import_jobs'::regclass AND NOT attisdropped
       AND attname IN ('current_lease_id', 'current_attempt_id')
    UNION ALL
    SELECT 'function ' || proname FROM pg_proc
     WHERE pronamespace = 'portled'::regnamespace AND proname = 'claim_extraction_job'
    UNION ALL
    SELECT 'policy ' || polname FROM pg_policy
     WHERE polrelid = 'portled.import_jobs'::regclass AND polname <> 'owner_isolation'
    UNION ALL
    SELECT 'index ' || indexname FROM pg_indexes
     WHERE schemaname = 'portled' AND indexname = 'ix_import_jobs_claim'
    UNION ALL
    SELECT 'dispatch reads ' || attname FROM pg_attribute
     WHERE attrelid = 'portled.import_jobs'::regclass AND attnum > 0
       AND has_column_privilege('portled_job_dispatch', attrelid, attnum, 'SELECT')
    ORDER BY 1
    """
)


async def queue_objects(engine: AsyncEngine) -> list[str]:
    async with engine.connect() as connection:
        return list(await connection.scalars(QUEUE_OBJECTS))


async def test_the_downgrade_drops_the_queue_and_the_upgrade_adds_it(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate("0018")
    engine = create_database_engine(unmigrated_database.settings_for("portled_api"))
    try:
        upgraded = await queue_objects(engine)
        unmigrated_database.downgrade("0017")
        downgraded = await queue_objects(engine)
        unmigrated_database.migrate("0018")
        upgraded_again = await queue_objects(engine)
    finally:
        await engine.dispose()

    assert upgraded == upgraded_again
    assert "function claim_extraction_job" in upgraded
    assert "table job_leases" in upgraded
    assert downgraded == []

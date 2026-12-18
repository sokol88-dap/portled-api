"""Revision 0019 downgrades to 0018's claim and privileges, and upgrades again."""

from typing import TYPE_CHECKING

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from src.db.engine import create_database_engine

if TYPE_CHECKING:
    from conftest import PrivilegesOf, WorkerDatabase

LEASE_OBJECTS = text(
    """
    SELECT 'column ' || attrelid::regclass || '.' || attname FROM pg_attribute
     WHERE attrelid IN ('portled.import_jobs'::regclass, 'portled.job_leases'::regclass,
                        'portled.import_attempts'::regclass)
       AND attnum > 0 AND NOT attisdropped
       AND attname IN ('technical_failures', 'last_failure_code', 'progressed',
                       'end_digest', 'end_response', 'inference_location',
                       'duration_seconds')
    UNION ALL
    SELECT 'function ' || oid::regprocedure FROM pg_proc
     WHERE pronamespace = 'portled'::regnamespace
       AND proname IN ('claim_extraction_job', 'job_lease_for_token')
    UNION ALL
    SELECT 'policy ' || polname FROM pg_policy WHERE polname LIKE 'job_dispatch%'
    ORDER BY 1
    """
)
CLAIM_0018 = (
    "portled.claim_extraction_job(text[],text,timestamp with time zone,"
    "timestamp with time zone,bytea)"
)


async def lease_objects(engine: AsyncEngine) -> list[str]:
    async with engine.connect() as connection:
        return list(await connection.scalars(LEASE_OBJECTS))


async def test_the_downgrade_restores_the_claim_of_0018_and_the_upgrade_runs_again(
    unmigrated_database: WorkerDatabase, privileges_of: PrivilegesOf
) -> None:
    unmigrated_database.migrate("0018")
    engine = create_database_engine(unmigrated_database.settings_for("portled_api"))
    try:
        dispatch_at_0018 = await privileges_of(engine, "portled_job_dispatch")
        at_0018 = await lease_objects(engine)
        unmigrated_database.migrate("0019")
        upgraded = await lease_objects(engine)
        unmigrated_database.downgrade("0018")
        downgraded = await lease_objects(engine)
        dispatch_downgraded = await privileges_of(engine, "portled_job_dispatch")
        unmigrated_database.migrate("0019")
        upgraded_again = await lease_objects(engine)
    finally:
        await engine.dispose()

    assert downgraded == at_0018
    assert dispatch_downgraded == dispatch_at_0018
    assert upgraded == upgraded_again
    assert "function portled.job_lease_for_token(bytea)" in upgraded
    assert f"function {CLAIM_0018}" in downgraded
    assert "column portled.job_leases.end_digest" in upgraded

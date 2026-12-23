"""Revision 0024 downgrades, and its upgrade runs again."""

from typing import TYPE_CHECKING

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from src.db.engine import create_database_engine

if TYPE_CHECKING:
    from conftest import WorkerDatabase

COMMIT_OBJECTS = text(
    """
    WITH changed AS (
        SELECT oid, relname FROM pg_class
         WHERE relnamespace = 'portled'::regnamespace
           AND relname IN ('operation_revisions', 'balance_snapshots', 'movements',
                           'operation_sources', 'evidence_links', 'deposit_terms',
                           'deposit_expected_payments', 'import_jobs')
    )
    SELECT 'column ' || relname || '.' || attname || ' default ' || coalesce(
             pg_get_expr(adbin, adrelid), 'none')
           || CASE WHEN has_column_privilege(
                'portled_api', attrelid, attnum, 'INSERT')
              THEN ' insertable' ELSE '' END
      FROM changed
      JOIN pg_attribute ON attrelid = changed.oid
      LEFT JOIN pg_attrdef ON adrelid = attrelid AND adnum = attnum
     WHERE attnum > 0 AND NOT attisdropped
    UNION ALL
    SELECT 'constraint ' || conname || ' ' || pg_get_constraintdef(pg_constraint.oid)
      FROM changed JOIN pg_constraint ON conrelid = changed.oid
     WHERE contype <> 'n'
    UNION ALL
    SELECT 'index ' || pg_get_indexdef(indexrelid)
      FROM changed JOIN pg_index ON indrelid = changed.oid
    ORDER BY 1
    """
)
ADDED = {
    "column operation_revisions.source_kind default 'manual'::text insertable",
    "column operation_revisions.import_job_id default none insertable",
    "column balance_snapshots.source_kind default 'manual'::text insertable",
    "column balance_snapshots.import_job_id default none insertable",
    "column deposit_terms.source_kind default 'manual'::text insertable",
    "column deposit_expected_payments.source default 'manual'::text insertable",
    "column import_jobs.committed_at default none insertable",
    "column import_jobs.commit_result default none insertable",
}
# What a record's parts are read by.
INDEXED = {
    ("movements", "operation_id"),
    ("operation_sources", "operation_id"),
    ("evidence_links", "operation_id"),
    ("evidence_links", "balance_snapshot_id"),
}


async def commit_objects(engine: AsyncEngine) -> list[str]:
    async with engine.connect() as connection:
        return list(await connection.scalars(COMMIT_OBJECTS))


async def test_the_downgrade_removes_the_commit_and_the_upgrade_runs_again(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate("0023")
    engine = create_database_engine(unmigrated_database.settings_for("portled_api"))
    try:
        at_0023 = await commit_objects(engine)
        unmigrated_database.migrate("0024")
        upgraded = await commit_objects(engine)
        unmigrated_database.downgrade("0023")
        downgraded = await commit_objects(engine)
        unmigrated_database.migrate("0024")
        upgraded_again = await commit_objects(engine)
    finally:
        await engine.dispose()

    assert downgraded == at_0023
    assert upgraded == upgraded_again
    added = set(upgraded) - set(at_0023)
    assert {each for each in added if each.startswith("column ")} == ADDED
    for table, column in INDEXED:
        assert any(
            f"ON portled.{table} USING btree (owner_id, {column})" in each
            for each in added
        ), (table, column)
    # The import a record came from is an import of the same owner.
    for table in ("operation_revisions", "balance_snapshots"):
        assert any(
            each.startswith(f"constraint fk_{table}_")
            and "FOREIGN KEY (owner_id, import_job_id)" in each
            for each in added
        ), table

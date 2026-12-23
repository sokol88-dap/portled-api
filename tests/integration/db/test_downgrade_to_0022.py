"""Revision 0023 downgrades, and its upgrade runs again."""

from typing import TYPE_CHECKING

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from src.db.engine import create_database_engine

if TYPE_CHECKING:
    from conftest import WorkerDatabase

REVIEW_OBJECTS = text(
    """
    SELECT 'column ' || relname || '.' || attname || ' default ' || coalesce(
             pg_get_expr(adbin, adrelid), 'none')
           || CASE WHEN has_column_privilege(
                'portled_api', attrelid, attnum, 'UPDATE')
              THEN ' updatable' ELSE '' END
      FROM pg_attribute
      JOIN pg_class ON pg_class.oid = attrelid
      LEFT JOIN pg_attrdef ON adrelid = attrelid AND adnum = attnum
     WHERE attrelid IN ('portled.draft_items'::regclass,
                        'portled.import_account_refs'::regclass,
                        'portled.import_jobs'::regclass)
       AND attnum > 0 AND NOT attisdropped
    UNION ALL
    SELECT 'constraint ' || conname || ' ' || pg_get_constraintdef(oid)
      FROM pg_constraint
     WHERE conrelid IN ('portled.draft_items'::regclass,
                        'portled.import_jobs'::regclass)
       AND contype <> 'n'
    ORDER BY 1
    """
)


async def review_objects(engine: AsyncEngine) -> list[str]:
    async with engine.connect() as connection:
        return list(await connection.scalars(REVIEW_OBJECTS))


async def test_the_downgrade_removes_the_review_and_the_upgrade_runs_again(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate("0022")
    engine = create_database_engine(unmigrated_database.settings_for("portled_api"))
    try:
        at_0022 = await review_objects(engine)
        unmigrated_database.migrate("0023")
        upgraded = await review_objects(engine)
        unmigrated_database.downgrade("0022")
        downgraded = await review_objects(engine)
        unmigrated_database.migrate("0023")
        upgraded_again = await review_objects(engine)
    finally:
        await engine.dispose()

    assert downgraded == at_0022
    assert upgraded == upgraded_again
    assert {
        "column import_jobs.revision default 1 updatable",
        "column import_account_refs.mapped_account_id default none updatable",
        "column draft_items.issues default none updatable",
        "column draft_items.edits default '{}'::jsonb updatable",
        "column draft_items.status default 'pending'::text updatable",
        "column draft_items.decision_with_item_id default none updatable",
    } <= set(upgraded)
    # The partner of a joined pair is an item of the same owner.
    assert any(
        "FOREIGN KEY (owner_id, decision_with_item_id)" in each for each in upgraded
    )

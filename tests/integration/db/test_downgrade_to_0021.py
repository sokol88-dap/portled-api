"""Revision 0022 downgrades, and its upgrade runs again."""

from typing import TYPE_CHECKING

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from src.db.engine import create_database_engine

if TYPE_CHECKING:
    from conftest import WorkerDatabase

MATCHING_OBJECTS = text(
    """
    SELECT 'column ' || attname || ' default ' || coalesce(
             pg_get_expr(adbin, adrelid), 'none')
           || CASE WHEN has_column_privilege(
                'portled_api', attrelid, attnum, 'UPDATE')
              THEN ' updatable' ELSE '' END
      FROM pg_attribute
      LEFT JOIN pg_attrdef ON adrelid = attrelid AND adnum = attnum
     WHERE attrelid = 'portled.draft_items'::regclass
       AND attnum > 0 AND NOT attisdropped
    UNION ALL
    SELECT 'check ' || conname FROM pg_constraint
     WHERE conrelid = 'portled.draft_items'::regclass AND contype = 'c'
    UNION ALL
    SELECT 'table ' || relname FROM pg_class
     WHERE oid = to_regclass('portled.evidence_links')
    UNION ALL
    SELECT 'index ' || indexname FROM pg_indexes
     WHERE schemaname = 'portled' AND tablename = 'evidence_refs'
    ORDER BY 1
    """
)


async def matching_objects(engine: AsyncEngine) -> list[str]:
    async with engine.connect() as connection:
        return list(await connection.scalars(MATCHING_OBJECTS))


async def test_the_downgrade_removes_matching_and_the_upgrade_runs_again(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate("0021")
    engine = create_database_engine(unmigrated_database.settings_for("portled_api"))
    try:
        at_0021 = await matching_objects(engine)
        unmigrated_database.migrate("0022")
        upgraded = await matching_objects(engine)
        unmigrated_database.downgrade("0021")
        downgraded = await matching_objects(engine)
        unmigrated_database.migrate("0022")
        upgraded_again = await matching_objects(engine)
    finally:
        await engine.dispose()

    assert downgraded == at_0021
    assert upgraded == upgraded_again
    # Every completion writes its items' candidates: none is left to a default.
    assert {
        "column candidates default none updatable",
        "column proposed_decision default none updatable",
        "column issues default none",
        "check ck_draft_items_candidates",
        "check ck_draft_items_proposed_decision",
        "table evidence_links",
        "index ix_evidence_refs_owner_id_file_id",
    } <= set(upgraded)

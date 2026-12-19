"""Revision 0020 downgrades, and its upgrade runs again."""

from typing import TYPE_CHECKING

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from src.db.engine import create_database_engine

if TYPE_CHECKING:
    from conftest import WorkerDatabase

RESULT_OBJECTS = text(
    """
    SELECT 'table ' || tablename FROM pg_tables
     WHERE schemaname = 'portled'
       AND tablename IN ('import_chunks', 'document_fragments', 'import_account_refs',
                         'draft_items', 'evidence_refs')
    UNION ALL
    SELECT 'column ' || attrelid::regclass || '.' || attname FROM pg_attribute
     WHERE attrelid IN ('portled.import_attempts'::regclass,
                        'portled.stored_files'::regclass)
       AND attnum > 0 AND NOT attisdropped
    UNION ALL
    SELECT 'check ' || conname FROM pg_constraint
     WHERE conrelid IN ('portled.import_attempts'::regclass,
                        'portled.stored_files'::regclass)
       AND contype = 'c'
    ORDER BY 1
    """
)


async def result_objects(engine: AsyncEngine) -> list[str]:
    async with engine.connect() as connection:
        return list(await connection.scalars(RESULT_OBJECTS))


async def test_the_downgrade_removes_the_results_and_the_upgrade_runs_again(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate("0019")
    engine = create_database_engine(unmigrated_database.settings_for("portled_api"))
    try:
        at_0019 = await result_objects(engine)
        unmigrated_database.migrate("0020")
        upgraded = await result_objects(engine)
        unmigrated_database.downgrade("0019")
        downgraded = await result_objects(engine)
        unmigrated_database.migrate("0020")
        upgraded_again = await result_objects(engine)
    finally:
        await engine.dispose()

    assert downgraded == at_0019
    assert upgraded == upgraded_again
    assert "table evidence_refs" in upgraded
    assert "column portled.import_attempts.checkpoint_key" in upgraded
    assert "check ck_stored_files_detected_format" in upgraded

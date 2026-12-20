"""Revision 0021 downgrades, and its upgrade runs again."""

from typing import TYPE_CHECKING

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from src.db.engine import create_database_engine

if TYPE_CHECKING:
    from conftest import WorkerDatabase

DRAFT_ITEM_OBJECTS = text(
    """
    SELECT 'column ' || attname || ' default ' || coalesce(
             pg_get_expr(adbin, adrelid), 'none')
      FROM pg_attribute
      LEFT JOIN pg_attrdef ON adrelid = attrelid AND adnum = attnum
     WHERE attrelid = 'portled.draft_items'::regclass
       AND attnum > 0 AND NOT attisdropped
    UNION ALL
    SELECT 'check ' || conname FROM pg_constraint
     WHERE conrelid = 'portled.draft_items'::regclass AND contype = 'c'
    ORDER BY 1
    """
)


async def draft_item_objects(engine: AsyncEngine) -> list[str]:
    async with engine.connect() as connection:
        return list(await connection.scalars(DRAFT_ITEM_OBJECTS))


async def test_the_downgrade_removes_the_issues_and_the_upgrade_runs_again(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate("0020")
    engine = create_database_engine(unmigrated_database.settings_for("portled_api"))
    try:
        at_0020 = await draft_item_objects(engine)
        unmigrated_database.migrate("0021")
        upgraded = await draft_item_objects(engine)
        unmigrated_database.downgrade("0020")
        downgraded = await draft_item_objects(engine)
        unmigrated_database.migrate("0021")
        upgraded_again = await draft_item_objects(engine)
    finally:
        await engine.dispose()

    assert downgraded == at_0020
    assert upgraded == upgraded_again
    # Every completion writes its items' issues: none is left to a default.
    assert "column issues default none" in upgraded
    assert "check ck_draft_items_issues" in upgraded

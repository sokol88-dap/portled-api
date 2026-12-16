"""Revision 0016 downgrades, and its upgrade runs again."""

import asyncio
import time
from typing import TYPE_CHECKING

from sqlalchemy import text

from src.db.engine import create_database_engine

if TYPE_CHECKING:
    from conftest import PrivilegesOf, WorkerDatabase

WAITING_FOR_A_LOCK = text(
    "SELECT count(*) FROM pg_stat_activity"
    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
)
QUEUE_LIMIT = 10


async def test_the_downgrade_gives_the_retired_worker_role_its_grants_back(
    unmigrated_database: WorkerDatabase, privileges_of: PrivilegesOf
) -> None:
    """``test_upgrade_to_0016.py`` checks the grants at 0015 against the docs."""
    unmigrated_database.migrate("0015")
    engine = create_database_engine(unmigrated_database.settings_for("portled_api"))
    try:
        granted = await privileges_of(engine, "portled_worker")
        unmigrated_database.migrate("0016")
        revoked = await privileges_of(engine, "portled_worker")

        unmigrated_database.downgrade("0015")
        downgraded = await privileges_of(engine, "portled_worker")
        unmigrated_database.migrate("0016")
        upgraded_again = await privileges_of(engine, "portled_worker")
    finally:
        await engine.dispose()

    assert revoked != granted
    assert downgraded == granted
    assert upgraded_again == revoked


async def test_an_analyze_of_a_table_it_grants_on_and_a_longer_downgrade_both_finish(
    unmigrated_database: WorkerDatabase,
) -> None:
    """The ANALYZE stands in for autovacuum: it holds the table from before the
    downgrade starts, then updates the table's statistics while the downgrade waits.
    Revision 0011's downgrade then needs the table, which ``quotes`` refers to."""
    unmigrated_database.migrate()
    engine = create_database_engine(
        unmigrated_database.settings_for("portled_migrator")
    )
    try:
        async with engine.connect() as analyze:
            await analyze.execute(
                text("LOCK TABLE portled.ref_currencies IN SHARE UPDATE EXCLUSIVE MODE")
            )
            downgrade = asyncio.create_task(
                asyncio.to_thread(unmigrated_database.downgrade, "0010")
            )
            async with engine.connect() as watch:
                live = await watch.execution_options(isolation_level="AUTOCOMMIT")
                deadline = time.monotonic() + QUEUE_LIMIT
                while not await live.scalar(WAITING_FOR_A_LOCK):
                    assert time.monotonic() < deadline, "the downgrade never waited"
            await analyze.execute(text("ANALYZE portled.ref_currencies"))
            await analyze.commit()
        await downgrade
        async with engine.connect() as connection:
            version = await connection.scalar(
                text("SELECT version_num FROM alembic_version")
            )
    finally:
        await engine.dispose()

    assert version == "0010"

"""Revision 0016 downgrades, and its upgrade runs again."""

from typing import TYPE_CHECKING

from src.db.engine import create_database_engine

if TYPE_CHECKING:
    from conftest import PrivilegesOf, WorkerDatabase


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

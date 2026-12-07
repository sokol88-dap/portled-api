"""Revision 0010, the deposit terms and the rest of the owner settings, has a
working downgrade, and an upgrade keeps each owner's settings
(docs/data-model.md#migration-conventions)."""

from typing import TYPE_CHECKING

from sqlalchemy import text

from src.common.ids import OwnerId, new_id
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import WorkerDatabase

TERMS_TABLES = {"deposit_terms", "deposit_expected_payments"}
NEW_SETTINGS = {"allow_cloud_processing", "updated_at"}


async def schema_of(database: WorkerDatabase) -> tuple[set[str], set[str]]:
    """The tables of schema ``portled`` and the columns of ``owner_settings``."""
    engine = create_database_engine(database.settings_for("portled_migrator"))
    try:
        async with engine.connect() as connection:
            tables = await connection.scalars(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'portled'")
            )
            columns = await connection.scalars(
                text(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_schema = 'portled' AND table_name = 'owner_settings'"
                )
            )
            return set(tables), set(columns)
    finally:
        await engine.dispose()


async def test_the_downgrade_undoes_the_revision_and_the_upgrade_redoes_it(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate()
    upgraded = await schema_of(unmigrated_database)

    unmigrated_database.downgrade("0009")
    downgraded = await schema_of(unmigrated_database)
    unmigrated_database.migrate()

    assert TERMS_TABLES <= upgraded[0]
    assert NEW_SETTINGS <= upgraded[1]
    assert downgraded[0].isdisjoint(TERMS_TABLES)
    assert downgraded[1].isdisjoint(NEW_SETTINGS)
    assert await schema_of(unmigrated_database) == upgraded


async def test_an_owner_from_before_keeps_their_settings_with_cloud_processing_off(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate("0009")
    engine = create_database_engine(unmigrated_database.settings_for("portled_api"))
    try:
        uow = UnitOfWork(engine)
        owner = OwnerId(new_id())
        # A user and its settings, as revision 0009 had them.
        async with uow.owner_transaction(owner) as session:
            await session.execute(
                text(
                    "INSERT INTO portled.users (id, identity_issuer, identity_subject)"
                    " VALUES (:owner, 'https://identity.example/realms/portled',"
                    " 'alice')"
                ),
                {"owner": owner},
            )
            await session.execute(
                text(
                    "INSERT INTO portled.owner_settings"
                    " (owner_id, display_currency, goal_currency)"
                    " VALUES (:owner, 'GEL', 'USD')"
                ),
                {"owner": owner},
            )

        unmigrated_database.migrate()

        async with uow.owner_transaction(owner) as session:
            settings = (
                await session.execute(
                    text(
                        "SELECT display_currency, goal_currency, allow_cloud_processing,"
                        " updated_at IS NOT NULL FROM portled.owner_settings"
                    )
                )
            ).one()
    finally:
        await engine.dispose()

    assert tuple(settings) == ("GEL", "USD", False, True)

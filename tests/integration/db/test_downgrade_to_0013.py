"""Revision 0014 downgrades, and its upgrade runs again."""

from datetime import date
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import text

from src.common.ids import OwnerId, new_id
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import WorkerDatabase

ISSUER = "https://identity.example/realms/portled"


async def snapshot_columns(database: WorkerDatabase) -> set[str]:
    engine = create_database_engine(database.settings_for("portled_migrator"))
    try:
        async with engine.connect() as connection:
            return set(
                await connection.scalars(
                    text(
                        "SELECT column_name FROM information_schema.columns"
                        " WHERE table_schema = 'portled'"
                        " AND table_name = 'balance_snapshots'"
                    )
                )
            )
    finally:
        await engine.dispose()


async def test_the_downgrade_undoes_the_revision_and_the_upgrade_redoes_it(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate("0014")
    upgraded = await snapshot_columns(unmigrated_database)

    unmigrated_database.downgrade("0013")
    downgraded = await snapshot_columns(unmigrated_database)
    unmigrated_database.migrate("0014")

    assert "source" in upgraded
    assert downgraded == upgraded - {"source"}
    assert await snapshot_columns(unmigrated_database) == upgraded


async def record_a_snapshot(database: WorkerDatabase, snapshot_id: UUID) -> OwnerId:
    """An owner's wallet with a statement of a coin, as revision 0014 stores it."""
    owner = OwnerId(new_id())
    account_id, asset_id = new_id(), new_id()
    engine = create_database_engine(database.settings_for("portled_api"))
    try:
        async with UnitOfWork(engine).owner_transaction(owner) as session:
            await session.execute(
                text(
                    "INSERT INTO portled.users (id, identity_issuer, identity_subject)"
                    " VALUES (:owner, :issuer, :subject)"
                ),
                {"owner": owner, "issuer": ISSUER, "subject": f"alice-{new_id()}"},
            )
            await session.execute(
                text(
                    "INSERT INTO portled.accounts"
                    " (owner_id, id, kind, label, tracking_mode)"
                    " VALUES (:owner, :id, 'wallet', 'Wallet', 'ledger')"
                ),
                {"owner": owner, "id": account_id},
            )
            await session.execute(
                text(
                    "INSERT INTO portled.assets (owner_id, id, asset_class, name)"
                    " VALUES (:owner, :id, 'crypto', 'Coin C')"
                ),
                {"owner": owner, "id": asset_id},
            )
            await session.execute(
                text(
                    "INSERT INTO portled.balance_snapshots (owner_id, id, account_id,"
                    " asset_id, observed_on, quantity, purpose, source)"
                    " VALUES (:owner, :id, :account, :asset, :on, 10, 'statement',"
                    " 'Wallet export')"
                ),
                {
                    "owner": owner,
                    "id": snapshot_id,
                    "account": account_id,
                    "asset": asset_id,
                    "on": date(2026, 11, 2),
                },
            )
    finally:
        await engine.dispose()
    return owner


async def source_of(
    database: WorkerDatabase, owner: OwnerId, snapshot_id: UUID
) -> str | None:
    engine = create_database_engine(database.settings_for("portled_api"))
    try:
        async with UnitOfWork(engine).owner_transaction(owner) as session:
            source: str | None = await session.scalar(
                text("SELECT source FROM portled.balance_snapshots WHERE id = :id"),
                {"id": snapshot_id},
            )
            return source
    finally:
        await engine.dispose()


async def test_a_snapshot_kept_through_the_downgrade_upgrades_with_an_unknown_source(
    unmigrated_database: WorkerDatabase,
) -> None:
    """The downgrade drops the source, so the upgrade can't know it again."""
    unmigrated_database.migrate("0014")
    snapshot_id = new_id()
    owner = await record_a_snapshot(unmigrated_database, snapshot_id)

    unmigrated_database.downgrade("0013")
    unmigrated_database.migrate("0014")

    assert await source_of(unmigrated_database, owner, snapshot_id) == "unknown"


async def snapshot_indexes(database: WorkerDatabase) -> set[str]:
    engine = create_database_engine(database.settings_for("portled_migrator"))
    try:
        async with engine.connect() as connection:
            return set(
                await connection.scalars(
                    text(
                        "SELECT indexname FROM pg_indexes"
                        " WHERE schemaname = 'portled'"
                        " AND tablename = 'balance_snapshots'"
                    )
                )
            )
    finally:
        await engine.dispose()


async def test_the_revision_indexes_snapshots_by_account_and_asset(
    unmigrated_database: WorkerDatabase,
) -> None:
    """Every posting looks up its holdings' openings by account and asset."""
    index = "ix_balance_snapshots_owner_id_account_id_asset_id"
    unmigrated_database.migrate("0014")
    upgraded = await snapshot_indexes(unmigrated_database)

    unmigrated_database.downgrade("0013")
    downgraded = await snapshot_indexes(unmigrated_database)

    assert index in upgraded
    assert downgraded == upgraded - {index}

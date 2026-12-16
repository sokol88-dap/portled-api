"""Upgrading to revision 0016 takes every privilege from the retired worker role,
and changes no row.

The rows are written in SQL, as revision 0015 stores them, so later changes to the
posting code never change what the upgrade starts from.
"""

from collections.abc import AsyncIterator
from datetime import date
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from src.common.ids import OwnerId, new_id
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import PrivilegesOf, WorkerDatabase

ISSUER = "https://identity.example/realms/portled"
# What revisions 0001 to 0015 granted portled_worker, with what PUBLIC gives it.
GRANTED_UNTIL_0016 = {
    "portled": "USAGE",
    "public": "USAGE",
    "portled.ref_countries": "SELECT",
    "portled.ref_currencies": "SELECT",
    "portled.institutions": "SELECT",
    "portled.accounts": "SELECT",
    "portled.account_currencies": "SELECT",
    "portled.assets": "SELECT",
    "portled.asset_identifiers": "SELECT",
    "portled.deposit_terms": "SELECT",
    "portled.deposit_expected_payments": "SELECT",
    "portled.operations": "SELECT",
    "portled.operation_revisions": "SELECT",
    "portled.movements": "SELECT",
    "portled.operation_components": "SELECT",
    "portled.operation_links": "SELECT",
    "portled.operation_sources": "SELECT",
    "portled.lots": "SELECT",
    "portled.lot_allocations": "SELECT",
    "portled.balance_snapshots": "SELECT",
    "portled.quotes": "SELECT",
    "portled.current_owner_id()": "EXECUTE",
}
GIVEN_BY_PUBLIC = {"public": "USAGE", "portled.current_owner_id()": "EXECUTE"}
TABLES = ("users", "accounts", "assets", "balance_snapshots")

type Rows = dict[str, list[tuple[object, ...]]]


@pytest.fixture
def database(unmigrated_database: WorkerDatabase) -> WorkerDatabase:
    unmigrated_database.migrate("0015")
    return unmigrated_database


@pytest.fixture
async def engine(database: WorkerDatabase) -> AsyncIterator[AsyncEngine]:
    engine = create_database_engine(database.settings_for("portled_api"))
    yield engine
    await engine.dispose()


async def test_the_upgrade_takes_every_privilege_from_the_retired_worker_role(
    database: WorkerDatabase, engine: AsyncEngine, privileges_of: PrivilegesOf
) -> None:
    worker_before = await privileges_of(engine, "portled_worker")
    api_before = await privileges_of(engine, "portled_api")

    database.migrate("0016")

    assert worker_before == GRANTED_UNTIL_0016
    assert await privileges_of(engine, "portled_worker") == GIVEN_BY_PUBLIC
    assert await privileges_of(engine, "portled_api") == api_before


async def record_a_wallet(uow: UnitOfWork) -> OwnerId:
    """An owner's wallet with a statement of a coin, as revision 0015 stores it."""
    owner = OwnerId(new_id())
    account_id, asset_id = new_id(), new_id()
    async with uow.owner_transaction(owner) as session:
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
                "id": new_id(),
                "account": account_id,
                "asset": asset_id,
                "on": date(2026, 11, 2),
            },
        )
    return owner


async def rows_of(uow: UnitOfWork, owner: OwnerId) -> Rows:
    async with uow.owner_transaction(owner) as session:
        return {
            table: [
                tuple(row)
                for row in await session.execute(
                    text(f"SELECT * FROM portled.{table} ORDER BY id")
                )
            ]
            for table in TABLES
        }


async def test_the_upgrade_keeps_every_row(
    database: WorkerDatabase, engine: AsyncEngine
) -> None:
    uow = UnitOfWork(engine)
    owner = await record_a_wallet(uow)
    before = await rows_of(uow, owner)

    database.migrate("0016")

    assert [len(before[table]) for table in TABLES] == [1, 1, 1, 1]
    assert await rows_of(uow, owner) == before

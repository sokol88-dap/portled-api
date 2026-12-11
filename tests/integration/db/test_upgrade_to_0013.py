"""Upgrading to revision 0013 marks the legs that took units out of an account
before lots existed, and its downgrade runs.

The rows are written in SQL, as revision 0012 stored them, so later changes to the
posting code never change what the upgrade starts from.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

import pytest
from sqlalchemy import text

from src.common.ids import OwnerId, new_id
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import WorkerDatabase

ISSUER = "https://identity.example/realms/portled"
SENT_ON = date(2026, 11, 3)
RECEIVED_ON = date(2026, 11, 5)


@dataclass(frozen=True, slots=True)
class Leg:
    role: str
    account_id: UUID | None
    asset_id: UUID
    quantity: Decimal
    effective_on: date = SENT_ON
    bucket: str = "available"


@dataclass(frozen=True, slots=True)
class Wallets:
    owner: OwnerId
    wallet_a: UUID = field(default_factory=new_id)
    wallet_b: UUID = field(default_factory=new_id)
    coin: UUID = field(default_factory=new_id)
    dollar: UUID = field(default_factory=new_id)


@pytest.fixture
def database(unmigrated_database: WorkerDatabase) -> WorkerDatabase:
    unmigrated_database.migrate("0012")
    return unmigrated_database


@pytest.fixture
async def uow(database: WorkerDatabase) -> AsyncIterator[UnitOfWork]:
    engine = create_database_engine(database.settings_for("portled_api"))
    yield UnitOfWork(engine)
    await engine.dispose()


async def add_wallets(uow: UnitOfWork) -> Wallets:
    """An owner with two wallets, a coin and a dollar, as revision 0012 holds them."""
    wallets = Wallets(OwnerId(new_id()))
    owner = {"owner": wallets.owner}
    async with uow.owner_transaction(wallets.owner) as session:
        await session.execute(
            text(
                "INSERT INTO portled.users (id, identity_issuer, identity_subject)"
                " VALUES (:owner, :issuer, :subject)"
            ),
            {**owner, "issuer": ISSUER, "subject": f"alice-{new_id()}"},
        )
        for account_id in (wallets.wallet_a, wallets.wallet_b):
            await session.execute(
                text(
                    "INSERT INTO portled.accounts"
                    " (owner_id, id, kind, label, tracking_mode)"
                    " VALUES (:owner, :id, 'wallet', 'Wallet', 'ledger')"
                ),
                {**owner, "id": account_id},
            )
        await session.execute(
            text(
                "INSERT INTO portled.assets (owner_id, id, asset_class, name, fiat_code)"
                " VALUES (:owner, :coin, 'crypto', 'Coin C', NULL),"
                "        (:owner, :dollar, 'fiat', 'US Dollar', 'USD')"
            ),
            {**owner, "coin": wallets.coin, "dollar": wallets.dollar},
        )
    return wallets


async def post_before_0013(
    uow: UnitOfWork, owner: OwnerId, operation_type: str, legs: list[Leg]
) -> None:
    """An operation as step 2.5 stored it: its legs name no lot and no lot status."""
    operation_id, revision_id = new_id(), new_id()
    async with uow.owner_transaction(owner) as session:
        await session.execute(
            text(
                "INSERT INTO portled.operations"
                " (owner_id, id, type, current_revision, status, occurred_on)"
                " VALUES (:owner, :id, :type, 1, 'active', :occurred_on)"
            ),
            {
                "owner": owner,
                "id": operation_id,
                "type": operation_type,
                "occurred_on": min(leg.effective_on for leg in legs),
            },
        )
        await session.execute(
            text(
                "INSERT INTO portled.operation_revisions"
                " (owner_id, id, operation_id, revision, kind, type, payload)"
                " VALUES (:owner, :id, :operation, 1, 'original', :type, '{}')"
            ),
            {
                "owner": owner,
                "id": revision_id,
                "operation": operation_id,
                "type": operation_type,
            },
        )
        for leg_no, leg in enumerate(legs, 1):
            await session.execute(
                text(
                    "INSERT INTO portled.movements (owner_id, id, operation_id,"
                    " revision_id, leg_no, holder_kind, account_id, asset_id, bucket,"
                    " quantity, effective_on, role, is_current)"
                    " VALUES (:owner, :id, :operation, :revision, :leg_no, :kind,"
                    " :account, :asset, :bucket, :quantity, :on, :role, true)"
                ),
                {
                    "owner": owner,
                    "id": new_id(),
                    "operation": operation_id,
                    "revision": revision_id,
                    "leg_no": leg_no,
                    "kind": "transit" if leg.account_id is None else "account",
                    "account": leg.account_id,
                    "asset": leg.asset_id,
                    "bucket": leg.bucket,
                    "quantity": leg.quantity,
                    "on": leg.effective_on,
                    "role": leg.role,
                },
            )


async def lot_statuses(
    uow: UnitOfWork, owner: OwnerId, asset_id: UUID
) -> list[tuple[str, str | None]]:
    async with uow.owner_transaction(owner) as session:
        rows = await session.execute(
            text(
                "SELECT role, lot_status FROM portled.movements"
                " WHERE asset_id = :asset ORDER BY operation_id, leg_no"
            ),
            {"asset": asset_id},
        )
        return [(row.role, row.lot_status) for row in rows]


async def test_non_fiat_units_taken_out_before_lots_existed_become_unresolved(
    database: WorkerDatabase, uow: UnitOfWork
) -> None:
    alice = await add_wallets(uow)
    a, b, coin, dollar = alice.wallet_a, alice.wallet_b, alice.coin, alice.dollar
    sent, fee, kept = Decimal("0.4"), Decimal("0.005"), Decimal("0.1")
    operations = [
        ("cash_in", [Leg("cash_in", a, coin, Decimal(1))]),
        (
            "transfer",
            [
                Leg("transfer_out", a, coin, -sent),
                Leg("transit_in", None, coin, sent, bucket="in_transit"),
                Leg("transit_out", None, coin, -sent, RECEIVED_ON, "in_transit"),
                Leg("transfer_in", b, coin, sent, RECEIVED_ON),
                Leg("fee", a, coin, -fee),
            ],
        ),
        (
            "restrict",
            [
                Leg("restrict", b, coin, -kept, RECEIVED_ON),
                Leg("restrict", b, coin, kept, RECEIVED_ON, "blocked"),
            ],
        ),
        ("cash_in", [Leg("cash_in", a, dollar, Decimal(10))]),
        (
            "transfer",
            [
                Leg("transfer_out", a, dollar, Decimal(-4)),
                Leg("transfer_in", b, dollar, Decimal(4)),
            ],
        ),
    ]
    for operation_type, legs in operations:
        await post_before_0013(uow, alice.owner, operation_type, legs)

    database.migrate("0013")

    assert await lot_statuses(uow, alice.owner, coin) == [
        ("cash_in", None),
        ("transfer_out", "unresolved"),
        ("transit_in", "unresolved"),
        ("transit_out", "unresolved"),
        ("transfer_in", "unresolved"),
        ("fee", "unresolved"),
        ("restrict", None),
        ("restrict", None),
    ]
    assert {status for _, status in await lot_statuses(uow, alice.owner, dollar)} == {
        None
    }


async def lot_status_checks_and_indexes(database: WorkerDatabase) -> list[str]:
    engine = create_database_engine(database.settings_for("portled_migrator"))
    try:
        async with engine.connect() as connection:
            checks = await connection.scalars(
                text(
                    "SELECT conname FROM pg_constraint"
                    " WHERE conrelid = 'portled.movements'::regclass"
                    " AND conname LIKE '%lot_status%'"
                )
            )
            indexes = await connection.scalars(
                text(
                    "SELECT indexname FROM pg_indexes WHERE schemaname = 'portled'"
                    " AND tablename = 'lot_allocations' AND indexname LIKE 'ix_%'"
                    " ORDER BY indexname"
                )
            )
            return [*checks, *indexes]
    finally:
        await engine.dispose()


async def test_the_downgrade_undoes_the_revision_and_the_upgrade_redoes_it(
    database: WorkerDatabase,
) -> None:
    database.migrate("0013")
    upgraded = await lot_status_checks_and_indexes(database)

    database.downgrade("0012")
    downgraded = await lot_status_checks_and_indexes(database)
    database.migrate("0013")

    assert upgraded == [
        "ck_movements_lot_status",
        "ix_lot_allocations_owner_id_lot_id",
        "ix_lot_allocations_owner_id_movement_id",
    ]
    assert downgraded == []
    assert await lot_status_checks_and_indexes(database) == upgraded

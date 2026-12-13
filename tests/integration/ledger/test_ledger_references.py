"""Within one owner's ledger, the rows a row points at must agree with each other."""

from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import insert
from sqlalchemy.exc import IntegrityError

from src.catalog.tables import assets
from src.common.ids import new_id
from src.db.errors import violated_constraint
from src.db.uow import UnitOfWork
from src.ledger.tables import (
    balance_snapshots,
    idempotency_keys,
    lot_allocations,
    lots,
    movements,
    operations,
)

if TYPE_CHECKING:
    from conftest import MakeLedger

LATER = date(2024, 6, 12)


async def test_a_movement_cannot_name_another_operations_revision(
    api_uow: UnitOfWork, make_ledger: MakeLedger
) -> None:
    alice = await make_ledger("alice")
    legs = alice.transfer_legs(alice.sender, alice.receiver, (new_id(), new_id()))

    with pytest.raises(IntegrityError) as refused:
        async with api_uow.owner_transaction(alice.owner) as session:
            await session.execute(
                insert(movements), [{**leg, "operation_id": alice.fee} for leg in legs]
            )

    assert violated_constraint(refused.value) == (
        "fk_movements_owner_id_revision_id_operation_id_operatio_0883"
    )


async def test_an_operation_cannot_commit_without_its_current_revision(
    api_uow: UnitOfWork, make_ledger: MakeLedger
) -> None:
    alice = await make_ledger("alice")

    with pytest.raises(IntegrityError) as refused:
        async with api_uow.owner_transaction(alice.owner) as session:
            await session.execute(
                insert(operations).values(
                    owner_id=alice.owner,
                    id=new_id(),
                    type="cash_in",
                    current_revision=1,
                    status="active",
                    occurred_on=LATER,
                )
            )

    assert violated_constraint(refused.value) == (
        "fk_operations_owner_id_id_current_revision_operation_revisions"
    )


async def test_a_lot_allocation_cannot_move_a_lot_of_another_asset(
    api_uow: UnitOfWork, make_ledger: MakeLedger
) -> None:
    """The lot is of a second asset, the movement of the ledger's own."""
    alice = await make_ledger("alice")
    other_asset, other_lot = new_id(), new_id()

    with pytest.raises(IntegrityError) as refused:
        async with api_uow.owner_transaction(alice.owner) as session:
            await session.execute(
                insert(assets).values(
                    owner_id=alice.owner,
                    id=other_asset,
                    asset_class="crypto",
                    name="Coin D",
                )
            )
            await session.execute(
                insert(lots).values(
                    owner_id=alice.owner,
                    id=other_lot,
                    asset_id=other_asset,
                    origin_operation_id=alice.buy,
                    acquired_on=LATER,
                    original_quantity=Decimal(1),
                    cost_status="unknown",
                )
            )
            await session.execute(
                insert(lot_allocations).values(
                    alice.lot_allocation(alice.received, other_lot, Decimal(1))
                )
            )

    assert violated_constraint(refused.value) == (
        "fk_lot_allocations_owner_id_lot_id_asset_id_lots"
    )


async def test_a_snapshot_supersedes_only_one_of_its_own_account_and_asset(
    api_uow: UnitOfWork, make_ledger: MakeLedger
) -> None:
    """Alice's snapshot is of the receiving wallet; this one is of the sender."""
    alice = await make_ledger("alice")

    with pytest.raises(IntegrityError) as refused:
        async with api_uow.owner_transaction(alice.owner) as session:
            await session.execute(
                insert(balance_snapshots).values(
                    owner_id=alice.owner,
                    id=new_id(),
                    account_id=alice.sender,
                    asset_id=alice.asset,
                    observed_on=LATER,
                    quantity=Decimal(0),
                    purpose="statement",
                    source="Statement 2",
                    supersedes_id=alice.snapshot,
                )
            )

    assert violated_constraint(refused.value) == (
        "fk_balance_snapshots_owner_id_supersedes_id_account_id__05b7"
    )


@pytest.mark.parametrize(
    "stored",
    [{"status_code": 201}, {"response": {"id": "0193"}}],
    ids=["status-without-response", "response-without-status"],
)
async def test_an_idempotency_key_stores_its_status_and_response_together(
    api_uow: UnitOfWork, make_ledger: MakeLedger, stored: dict[str, object]
) -> None:
    alice = await make_ledger("alice")

    with pytest.raises(IntegrityError) as refused:
        async with api_uow.owner_transaction(alice.owner) as session:
            await session.execute(
                insert(idempotency_keys).values(
                    owner_id=alice.owner,
                    id=new_id(),
                    method="POST",
                    resource="POST /operations",
                    key="transfer-2",
                    fingerprint=bytes(32),
                    **stored,
                )
            )

    assert violated_constraint(refused.value) == "ck_idempotency_keys_response"

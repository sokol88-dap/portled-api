"""Postings that race each other on the role engines.

Each racer is an asyncio task, and a barrier releases them together. Each race runs
20 times and checks only the end state (docs/testing.md#concurrency-tests). The
tests' day is 1 December 2026.
"""

import asyncio
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import TypeAdapter

from src.catalog import schemas as catalog_schemas
from src.catalog import service as catalog
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from src.ledger import schemas
from src.ledger import service as ledger
from src.ledger.idempotency import Reply
from src.portfolio import schemas as portfolio_schemas
from src.portfolio import service as portfolio

if TYPE_CHECKING:
    from conftest import MakeUser

TODAY = date(2026, 12, 1)
OPENED_ON = "2026-11-02"
SENT_ON = "2026-11-03"
RACES = 20
OPERATIONS: TypeAdapter[schemas.OperationRequest] = TypeAdapter(
    schemas.OperationRequest
)


async def open_wallet(uow: UnitOfWork, owner: OwnerId, coin: UUID) -> UUID:
    """A wallet that holds 10 coins from the day it opens."""
    wallet = catalog_schemas.NewAccount.model_validate(
        {
            "kind": "wallet",
            "label": "Wallet",
            "tracking_mode": "ledger",
            "opened_on": OPENED_ON,
        }
    )
    account_id = (await catalog.create_account(uow, owner, wallet, TODAY)).id
    funding = {
        "type": "cash_in",
        "account_id": str(account_id),
        "asset_id": str(coin),
        "quantity": "10",
        "booked_on": OPENED_ON,
    }
    await ledger.create_operation(uow, owner, OPERATIONS.validate_python(funding))
    return account_id


def transfer(sender: UUID, receiver: UUID, coin: UUID) -> schemas.OperationRequest:
    return OPERATIONS.validate_python(
        {
            "type": "transfer",
            "from_account_id": str(sender),
            "to_account_id": str(receiver),
            "asset_id": str(coin),
            "quantity": "3",
            "sent_on": SENT_ON,
            "received_on": SENT_ON,
        }
    )


async def transfer_both_ways_at_once(
    uow: UnitOfWork, owner: OwnerId, coin: UUID, wallet_a: UUID, wallet_b: UUID
) -> tuple[Reply, Reply]:
    barrier = asyncio.Barrier(2)

    async def send(sender: UUID, receiver: UUID) -> Reply:
        await barrier.wait()
        return await ledger.create_operation(
            uow, owner, transfer(sender, receiver, coin)
        )

    return await asyncio.gather(send(wallet_a, wallet_b), send(wallet_b, wallet_a))


async def quantities(uow: UnitOfWork, owner: OwnerId) -> list[Decimal | None]:
    query = portfolio_schemas.PositionQuery.model_validate({"as_of": SENT_ON})
    held = await portfolio.positions(uow, owner, query)
    return [position.balance.quantity for position in held]


async def test_transfers_in_opposite_directions_at_once_both_post(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    """Each locks both wallets in ID order, so neither waits for the other in turn."""
    for race in range(RACES):
        owner = await make_user(f"racer-{race}")
        coin = catalog_schemas.NewAsset.model_validate(
            {"class": "crypto", "name": "Coin C"}
        )
        coin_id = (await catalog.create_asset(api_uow, owner, coin)).id
        wallet_a = await open_wallet(api_uow, owner, coin_id)
        wallet_b = await open_wallet(api_uow, owner, coin_id)

        posted = await transfer_both_ways_at_once(
            api_uow, owner, coin_id, wallet_a, wallet_b
        )

        assert [reply.status_code for reply in posted] == [201, 201], f"race {race}"
        assert await quantities(api_uow, owner) == [Decimal(10)] * 2, f"race {race}"

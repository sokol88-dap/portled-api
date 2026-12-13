"""Corrections that race other writers on the role engines.

Each racer is an asyncio task, and a barrier releases them together. Each race runs
20 times and checks only the end state (docs/testing.md#concurrency-tests). The
tests' day is 1 December 2026.
"""

import asyncio
from collections.abc import Awaitable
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
from src.ledger.core.corrections import StaleRevision
from src.ledger.core.invariants import InsufficientQuantity
from src.ledger.idempotency import Reply
from src.portfolio import schemas as portfolio_schemas
from src.portfolio import service as portfolio

if TYPE_CHECKING:
    from conftest import MakeUser

TODAY = date(2026, 12, 1)
OPENED_ON = "2026-11-02"
SPENT_ON = "2026-11-03"
RACES = 20
OPERATIONS: TypeAdapter[schemas.OperationRequest] = TypeAdapter(
    schemas.OperationRequest
)


async def funded_wallet(uow: UnitOfWork, owner: OwnerId) -> tuple[UUID, UUID, UUID]:
    """A wallet, its coin, and the cash-in of the 10 coins it holds from the day
    it opens."""
    coin = catalog_schemas.NewAsset.model_validate({"class": "crypto", "name": "Coin"})
    coin_id = (await catalog.create_asset(uow, owner, coin)).id
    wallet = catalog_schemas.NewAccount.model_validate(
        {
            "kind": "wallet",
            "label": "Wallet",
            "tracking_mode": "ledger",
            "opened_on": OPENED_ON,
        }
    )
    wallet_id = (await catalog.create_account(uow, owner, wallet, TODAY)).id
    funding = await ledger.create_operation(
        uow, owner, OPERATIONS.validate_python(coins(wallet_id, coin_id, "cash_in"))
    )
    operation_id = UUID(str(funding.body["id"]))
    return wallet_id, coin_id, operation_id


def coins(wallet: UUID, coin: UUID, kind: str) -> dict[str, str]:
    return {
        "type": kind,
        "account_id": str(wallet),
        "asset_id": str(coin),
        "quantity": "10",
        "booked_on": OPENED_ON if kind == "cash_in" else SPENT_ON,
    }


def voided(revision: int) -> schemas.CorrectionRequest:
    return schemas.CorrectionRequest.model_validate(
        {"expected_revision": revision, "reason": "Entered twice", "void": True}
    )


async def at_once[T](*writers: Awaitable[T]) -> list[T | BaseException]:
    """Release the writers together, each one's reply or refusal in order."""
    barrier = asyncio.Barrier(len(writers))

    async def released(writer: Awaitable[T]) -> T:
        await barrier.wait()
        return await writer

    return await asyncio.gather(
        *(released(writer) for writer in writers), return_exceptions=True
    )


async def test_of_two_corrections_of_one_revision_only_the_first_is_made(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    """The operation's lock makes the second wait, then see the new revision."""
    for race in range(RACES):
        owner = await make_user(f"corrector-{race}")
        _, _, operation_id = await funded_wallet(api_uow, owner)

        outcomes = await at_once(
            ledger.correct_operation(api_uow, owner, operation_id, voided(1)),
            ledger.correct_operation(api_uow, owner, operation_id, voided(1)),
        )

        made = [outcome for outcome in outcomes if isinstance(outcome, Reply)]
        stale = [outcome for outcome in outcomes if isinstance(outcome, StaleRevision)]
        assert (len(made), len(stale)) == (1, 1), f"race {race}: {outcomes}"
        operation = await ledger.get_operation(api_uow, owner, operation_id)
        assert len(operation.revisions) == 2, f"race {race}"


async def test_a_void_and_a_debit_that_needs_what_it_voids_never_both_succeed(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    """Both lock the wallet, so the second checks its balance against the first."""
    for race in range(RACES):
        owner = await make_user(f"voider-{race}")
        wallet, coin, funding = await funded_wallet(api_uow, owner)
        debit = OPERATIONS.validate_python(coins(wallet, coin, "cash_out"))

        outcomes = await at_once(
            ledger.correct_operation(api_uow, owner, funding, voided(1)),
            ledger.create_operation(api_uow, owner, debit),
        )

        refusals = [
            outcome for outcome in outcomes if isinstance(outcome, InsufficientQuantity)
        ]
        assert len(refusals) == 1, f"race {race}: {outcomes}"
        query = portfolio_schemas.PositionQuery.model_validate({"as_of": SPENT_ON})
        held = await portfolio.positions(api_uow, owner, query)
        assert [position.quantity for position in held] in ([], [Decimal(0)]), (
            f"race {race}"
        )

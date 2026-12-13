"""Openings that race each other, and reads of snapshots and legs that changes
commit in the middle of.

Each racer is an asyncio task, and a barrier releases them together. The race runs
20 times and checks only the end state (docs/testing.md#concurrency-tests). The
tests' day is 1 December 2026.
"""

import asyncio
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

import pytest
from pydantic import TypeAdapter
from sqlalchemy import Connection, event
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.util import await_

from src.catalog import schemas as catalog_schemas
from src.catalog import service as catalog
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from src.ledger import schemas
from src.ledger import service as ledger
from src.ledger.core.balances import OpeningExists
from src.ledger.service import SnapshotEntry
from src.portfolio import schemas as portfolio_schemas
from src.portfolio import service as portfolio

if TYPE_CHECKING:
    from conftest import MakeUser

TODAY = date(2026, 12, 1)
RACES = 20
OCTOBER_1 = "2026-10-01"
OPERATIONS: TypeAdapter[schemas.OperationRequest] = TypeAdapter(
    schemas.OperationRequest
)


async def open_wallet(uow: UnitOfWork, owner: OwnerId) -> tuple[UUID, UUID]:
    """A wallet with no opening yet, and a coin."""
    wallet = catalog_schemas.NewAccount.model_validate(
        {"kind": "wallet", "label": "Wallet", "tracking_mode": "ledger"}
    )
    coin = catalog_schemas.NewAsset.model_validate(
        {"class": "crypto", "name": "Coin C"}
    )
    account = await catalog.create_account(uow, owner, wallet, TODAY)
    asset = await catalog.create_asset(uow, owner, coin)
    return account.id, asset.id


def opening(
    account_id: UUID, asset_id: UUID, observed_on: str
) -> schemas.SnapshotRequest:
    return schemas.SnapshotRequest.model_validate(
        {
            "account_id": str(account_id),
            "asset_id": str(asset_id),
            "observed_on": observed_on,
            "quantity": "10",
            "purpose": "opening",
            "source": "Wallet export",
        }
    )


async def record_two_openings_at_once(
    uow: UnitOfWork, owner: OwnerId, account_id: UUID, asset_id: UUID
) -> tuple[SnapshotEntry | BaseException, SnapshotEntry | BaseException]:
    barrier = asyncio.Barrier(2)

    async def record(observed_on: str) -> SnapshotEntry:
        await barrier.wait()
        return await ledger.record_snapshot(
            uow, owner, opening(account_id, asset_id, observed_on)
        )

    return await asyncio.gather(
        record("2026-11-02"), record("2026-11-03"), return_exceptions=True
    )


async def test_of_two_openings_at_once_one_is_recorded_and_the_other_refused(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    """The account's lock makes the second read the first one's opening."""
    for race in range(RACES):
        owner = await make_user(f"racer-{race}")
        account_id, asset_id = await open_wallet(api_uow, owner)

        outcomes = await record_two_openings_at_once(
            api_uow, owner, account_id, asset_id
        )

        assert sorted(type(outcome).__name__ for outcome in outcomes) == [
            OpeningExists.__name__,
            SnapshotEntry.__name__,
        ], f"race {race}"
        filters = schemas.SnapshotFilters.model_validate(
            {"account_id": str(account_id)}
        )
        listed = await ledger.list_snapshots(api_uow, owner, filters)
        assert [entry.active for entry in listed] == [True], f"race {race}"


def snapshot(
    account_id: UUID, asset_id: UUID, observed_on: str, quantity: str, **fields: str
) -> schemas.SnapshotRequest:
    return schemas.SnapshotRequest.model_validate(
        {
            "account_id": str(account_id),
            "asset_id": str(asset_id),
            "observed_on": observed_on,
            "quantity": quantity,
            "purpose": "opening",
            "source": "Wallet export",
            **fields,
        }
    )


def cash_in(
    account_id: UUID, asset_id: UUID, quantity: str
) -> schemas.OperationRequest:
    return OPERATIONS.validate_python(
        {
            "type": "cash_in",
            "account_id": str(account_id),
            "asset_id": str(asset_id),
            "quantity": quantity,
            "booked_on": OCTOBER_1,
        }
    )


@contextmanager
def after_the_first_query_with(
    engine: AsyncEngine, text: str, action: Callable[[], Awaitable[object]]
) -> Generator[None]:
    """Run ``action`` in transactions of its own right after the first statement
    that contains ``text``."""
    ran = False

    def run_once(
        _connection: Connection,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        nonlocal ran
        if not ran and text in statement:
            ran = True
            await_(action())

    event.listen(engine.sync_engine, "after_cursor_execute", run_once)
    try:
        yield
    finally:
        event.remove(engine.sync_engine, "after_cursor_execute", run_once)


async def balance(uow: UnitOfWork, owner: OwnerId, asset_id: UUID) -> Decimal | None:
    query = portfolio_schemas.PositionQuery.model_validate(
        {"as_of": OCTOBER_1, "asset_id": str(asset_id)}
    )
    [position] = await portfolio.positions(uow, owner, query)
    return position.quantity


async def calculated(uow: UnitOfWork, owner: OwnerId, asset_id: UUID) -> Decimal | None:
    filters = schemas.SnapshotFilters.model_validate(
        {"purpose": "statement", "asset_id": str(asset_id)}
    )
    [statement] = await ledger.list_snapshots(uow, owner, filters)
    assert statement.reconciliation is not None
    return statement.reconciliation.calculated


async def lot_units(uow: UnitOfWork, owner: OwnerId, asset_id: UUID) -> Decimal:
    """Every unit GET /lots lists: here, all of them in no lot."""
    query = portfolio_schemas.LotQuery.model_validate(
        {"as_of": OCTOBER_1, "asset_id": str(asset_id)}
    )
    held = await portfolio.lots(uow, owner, query, None)
    return sum((holding.quantity for holding in held), Decimal(0))


@pytest.mark.parametrize(
    ("read", "first_table"),
    [
        (balance, "portled.movements"),
        (calculated, "portled.balance_snapshots"),
        (lot_units, "portled.movements"),
    ],
    ids=["positions", "snapshot-list", "lots"],
)
async def test_a_read_sees_changes_made_while_it_runs_whole_or_not_at_all(
    api_engine: AsyncEngine,
    api_uow: UnitOfWork,
    make_user: MakeUser,
    read: Callable[[UnitOfWork, OwnerId, UUID], Awaitable[Decimal | None]],
    first_table: str,
) -> None:
    """The opening of 100 becomes 90 and 7 more come in: 120 before, 117 after.

    A read that took the legs from before and the opening from after, or the other
    way round, would find 110 or 127, a balance that never was.
    """
    owner = await make_user("alice")
    account_id, asset_id = await open_wallet(api_uow, owner)
    opening = await ledger.record_snapshot(
        api_uow, owner, snapshot(account_id, asset_id, "2026-09-30", "100")
    )
    await ledger.create_operation(api_uow, owner, cash_in(account_id, asset_id, "20"))
    await ledger.record_snapshot(
        api_uow,
        owner,
        snapshot(account_id, asset_id, OCTOBER_1, "125", purpose="statement"),
    )

    async def correct_the_opening_and_credit_7() -> None:
        correction = snapshot(
            account_id,
            asset_id,
            "2026-09-30",
            "90",
            supersedes_id=str(opening.id),
            reason="Misread",
        )
        await ledger.record_snapshot(api_uow, owner, correction)
        await ledger.create_operation(
            api_uow, owner, cash_in(account_id, asset_id, "7")
        )

    with after_the_first_query_with(
        api_engine, first_table, correct_the_opening_and_credit_7
    ):
        seen = await read(api_uow, owner, asset_id)

    assert seen == Decimal(120)
    assert await read(api_uow, owner, asset_id) == Decimal(117)


async def test_an_observation_ranks_by_when_it_is_written_not_when_its_work_began(
    api_engine: AsyncEngine, api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    """The first statement's transaction begins, then a second one is recorded and
    committed before the first takes the account's lock. The first is written
    last, so of the two for one day, it counts."""
    owner = await make_user("alice")
    pension = catalog_schemas.NewAccount.model_validate(
        {"kind": "pension", "label": "Pension", "tracking_mode": "snapshot"}
    )
    account_id = (await catalog.create_account(api_uow, owner, pension, TODAY)).id
    coin = catalog_schemas.NewAsset.model_validate(
        {"class": "crypto", "name": "Coin C"}
    )
    asset_id = (await catalog.create_asset(api_uow, owner, coin)).id

    def statement(quantity: str) -> schemas.SnapshotRequest:
        return snapshot(account_id, asset_id, OCTOBER_1, quantity, purpose="statement")

    async def record_the_second() -> None:
        await ledger.record_snapshot(api_uow, owner, statement("110"))

    with after_the_first_query_with(api_engine, "set_config", record_the_second):
        await ledger.record_snapshot(api_uow, owner, statement("120"))

    assert await balance(api_uow, owner, asset_id) == Decimal(120)

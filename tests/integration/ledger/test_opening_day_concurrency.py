"""A posting and a change of its account's opening or closing day, interleaved
exactly.

One transaction pauses while it holds the account, until the other waits for it.
The tests' day is 1 December 2026.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from datetime import date
from typing import TYPE_CHECKING
from uuid import UUID

import pytest
from sqlalchemy import Connection, event, text
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.util import await_

from src.catalog import schemas as catalog_schemas
from src.catalog import service as catalog
from src.catalog.repository import Account
from src.common.errors import (
    ACCOUNT_CLOSED,
    ACCOUNT_NOT_OPENED,
    LEGS_AFTER_CLOSING,
    LEGS_BEFORE_OPENING,
    InvalidFields,
)
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from src.ledger import schemas
from src.ledger import service as ledger
from src.ledger.idempotency import Reply

if TYPE_CHECKING:
    from conftest import MakeUser

TODAY = date(2026, 12, 1)
BOOKED_ON = date(2026, 10, 5)
LATER_OPENING = catalog_schemas.AccountChanges.model_validate(
    {"opened_on": "2026-10-10"}
)
EARLIER_CLOSING = catalog_schemas.AccountChanges.model_validate(
    {"closed_on": "2026-10-04"}
)
WAITING_FOR_A_LOCK = text(
    "SELECT count(*) FROM pg_stat_activity"
    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
)
QUEUE_LIMIT = 10


async def open_wallet(
    uow: UnitOfWork, owner: OwnerId, opened_on: str | None = "2026-10-02"
) -> tuple[UUID, UUID]:
    """A wallet, by default one that opens on 2 October 2026, and an asset."""
    wallet = catalog_schemas.NewAccount.model_validate(
        {
            "kind": "wallet",
            "label": "Wallet A",
            "tracking_mode": "ledger",
            "opened_on": opened_on,
        }
    )
    coin = catalog_schemas.NewAsset.model_validate(
        {"class": "crypto", "name": "Coin C"}
    )
    opened = await catalog.create_account(uow, owner, wallet, TODAY)
    return opened.id, (await catalog.create_asset(uow, owner, coin)).id


def cash_in(account_id: UUID, asset_id: UUID) -> schemas.CashInRequest:
    return schemas.CashInRequest.model_validate(
        {
            "type": "cash_in",
            "account_id": str(account_id),
            "asset_id": str(asset_id),
            "quantity": "1",
            "booked_on": BOOKED_ON.isoformat(),
        }
    )


@contextmanager
def after_the_first(
    engine: AsyncEngine,
    statement_matches: Callable[[str], bool],
    action: Callable[[], Awaitable[None]],
) -> Generator[None]:
    """Run ``action`` once, after the first statement that matches. ``await_``
    holds that statement's transaction meanwhile."""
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
        if not ran and statement_matches(statement):
            ran = True
            await_(action())

    event.listen(engine.sync_engine, "after_cursor_execute", run_once)
    try:
        yield
    finally:
        event.remove(engine.sync_engine, "after_cursor_execute", run_once)


async def until_a_transaction_waits_for_a_lock(engine: AsyncEngine) -> None:
    deadline = time.monotonic() + QUEUE_LIMIT
    async with engine.connect() as connection:
        live = await connection.execution_options(isolation_level="AUTOCOMMIT")
        while not await live.scalar(WAITING_FOR_A_LOCK):
            assert time.monotonic() < deadline, "no transaction waited for the lock"


def locking_the_account(statement: str) -> bool:
    return statement.endswith("FOR UPDATE")


def writing_the_legs(statement: str) -> bool:
    return statement.startswith("INSERT INTO portled.movements")


@pytest.mark.parametrize("opened_on", ["2026-10-02", None], ids=["moved", "first-set"])
async def test_a_posting_that_waits_for_a_later_opening_day_is_checked_against_it(
    api_engine: AsyncEngine,
    api_uow: UnitOfWork,
    make_user: MakeUser,
    opened_on: str | None,
) -> None:
    """The opening day moves past the leg, or is set after it for the first time,
    while the posting waits to read it."""
    owner = await make_user("alice")
    wallet, coin = await open_wallet(api_uow, owner, opened_on)
    postings: list[asyncio.Task[Reply]] = []

    async def post_while_the_opening_day_moves() -> None:
        postings.append(
            asyncio.create_task(
                ledger.create_operation(api_uow, owner, cash_in(wallet, coin))
            )
        )
        await until_a_transaction_waits_for_a_lock(api_engine)

    with after_the_first(
        api_engine, locking_the_account, post_while_the_opening_day_moves
    ):
        moved = await catalog.change_account(
            api_uow, owner, wallet, LATER_OPENING, TODAY
        )

    with pytest.raises(InvalidFields) as refusal:
        await postings[0]
    assert moved.opened_on == date(2026, 10, 10)
    assert refusal.value.fields == (("booked_on", ACCOUNT_NOT_OPENED),)


async def test_an_opening_day_move_that_waits_for_a_posting_sees_its_leg(
    api_engine: AsyncEngine, api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    owner = await make_user("alice")
    wallet, coin = await open_wallet(api_uow, owner)
    moves: list[asyncio.Task[Account]] = []

    async def move_the_opening_day_while_posting() -> None:
        moves.append(
            asyncio.create_task(
                catalog.change_account(api_uow, owner, wallet, LATER_OPENING, TODAY)
            )
        )
        await until_a_transaction_waits_for_a_lock(api_engine)

    with after_the_first(
        api_engine, writing_the_legs, move_the_opening_day_while_posting
    ):
        posted = await ledger.create_operation(api_uow, owner, cash_in(wallet, coin))

    with pytest.raises(InvalidFields) as refusal:
        await moves[0]
    legs = schemas.Operation.model_validate(posted.body).movements
    assert [leg.effective_on for leg in legs] == [BOOKED_ON]
    assert refusal.value.fields == (("opened_on", LEGS_BEFORE_OPENING),)


async def test_a_posting_that_waits_for_its_account_to_close_is_checked_against_it(
    api_engine: AsyncEngine, api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    """The account closes before the leg's day while the posting waits to read it."""
    owner = await make_user("alice")
    wallet, coin = await open_wallet(api_uow, owner)
    postings: list[asyncio.Task[Reply]] = []

    async def post_while_the_account_closes() -> None:
        postings.append(
            asyncio.create_task(
                ledger.create_operation(api_uow, owner, cash_in(wallet, coin))
            )
        )
        await until_a_transaction_waits_for_a_lock(api_engine)

    with after_the_first(
        api_engine, locking_the_account, post_while_the_account_closes
    ):
        closed = await catalog.change_account(
            api_uow, owner, wallet, EARLIER_CLOSING, TODAY
        )

    with pytest.raises(InvalidFields) as refusal:
        await postings[0]
    assert closed.closed_on == date(2026, 10, 4)
    assert refusal.value.fields == (("booked_on", ACCOUNT_CLOSED),)


async def test_a_closing_that_waits_for_a_posting_sees_its_leg(
    api_engine: AsyncEngine, api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    owner = await make_user("alice")
    wallet, coin = await open_wallet(api_uow, owner)
    closings: list[asyncio.Task[Account]] = []

    async def close_the_account_while_posting() -> None:
        closings.append(
            asyncio.create_task(
                catalog.change_account(api_uow, owner, wallet, EARLIER_CLOSING, TODAY)
            )
        )
        await until_a_transaction_waits_for_a_lock(api_engine)

    with after_the_first(api_engine, writing_the_legs, close_the_account_while_posting):
        posted = await ledger.create_operation(api_uow, owner, cash_in(wallet, coin))

    with pytest.raises(InvalidFields) as refusal:
        await closings[0]
    legs = schemas.Operation.model_validate(posted.body).movements
    assert [leg.effective_on for leg in legs] == [BOOKED_ON]
    assert refusal.value.fields == (("closed_on", LEGS_AFTER_CLOSING),)

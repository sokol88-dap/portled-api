"""Two changes of one account at once (docs/api.md#deposit-terms).

A change locks the account, then reads it. One that waits for another's lock
therefore reads what that one committed, and answers with it. The tests' day is
1 December 2026.

The interleaving is placed exactly, not raced (docs/testing.md#concurrency-tests):
the first change stops right after it writes its terms, while it holds the
account's lock, until the second one waits for that lock. Then it commits.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING

from sqlalchemy import Connection, event, text
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.util import await_

from src.catalog import schemas, service
from src.catalog.repository import Account
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import MakeUser

TODAY = date(2026, 12, 1)
TERMS = schemas.AccountChanges.model_validate(
    {
        "terms": {
            "effective_on": "2026-10-02",
            "maturity_on": "2027-10-02",
            "rate": "4.00",
            "rate_unit": "percent_per_year",
        }
    }
)
RENAME = schemas.AccountChanges.model_validate({"label": "Deposit 41"})
# A transaction of this test's database that waits for a lock. Each statement
# runs in a transaction of its own, so each one reads the activity afresh.
WAITING_FOR_A_LOCK = text(
    "SELECT count(*) FROM pg_stat_activity"
    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
)
# Seconds to wait for the second change to queue for the lock.
QUEUE_LIMIT = 10


async def open_deposit(uow: UnitOfWork, owner: OwnerId) -> Account:
    bank_a = await service.create_institution(
        uow, owner, schemas.NewInstitution(name="Bank A", type="bank", country="GE")
    )
    new = schemas.NewAccount.model_validate(
        {
            "kind": "term_deposit",
            "label": "Term deposit 41",
            "tracking_mode": "ledger",
            "institution_id": str(bank_a.id),
        }
    )
    return await service.create_account(uow, owner, new, TODAY)


@contextmanager
def after_the_terms_are_written(
    engine: AsyncEngine, action: Callable[[], Awaitable[None]]
) -> Generator[None]:
    """Run ``action`` once, as soon as a statement on ``engine`` has written a
    version of deposit terms, before the transaction that sent it goes on.

    An event handler is synchronous. ``await_`` holds the transaction where it
    is until ``action`` is done, and the event loop runs other tasks meanwhile.
    """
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
        if not ran and statement.startswith("INSERT INTO portled.deposit_terms"):
            ran = True
            await_(action())

    # An async engine's events are those of the sync engine it wraps.
    event.listen(engine.sync_engine, "after_cursor_execute", run_once)
    try:
        yield
    finally:
        event.remove(engine.sync_engine, "after_cursor_execute", run_once)


async def until_a_transaction_waits_for_a_lock(engine: AsyncEngine) -> None:
    """Return once a transaction of this database waits for a lock. Each check
    asks PostgreSQL again, without sleeping in between."""
    deadline = time.monotonic() + QUEUE_LIMIT
    async with engine.connect() as connection:
        live = await connection.execution_options(isolation_level="AUTOCOMMIT")
        while not await live.scalar(WAITING_FOR_A_LOCK):
            assert time.monotonic() < deadline, "no transaction waited for the lock"


async def test_a_change_that_waits_for_another_answers_with_what_that_one_committed(
    api_engine: AsyncEngine, api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    owner = await make_user("alice")
    deposit = await open_deposit(api_uow, owner)
    renames: list[asyncio.Task[Account]] = []

    async def rename_while_the_terms_are_added() -> None:
        renames.append(
            asyncio.create_task(
                service.change_account(api_uow, owner, deposit.id, RENAME, TODAY)
            )
        )
        await until_a_transaction_waits_for_a_lock(api_engine)

    with after_the_terms_are_written(api_engine, rename_while_the_terms_are_added):
        with_terms = await service.change_account(
            api_uow, owner, deposit.id, TERMS, TODAY
        )
    renamed = [await rename for rename in renames]

    assert with_terms.terms is not None
    assert renamed == [replace(with_terms, label="Deposit 41")]

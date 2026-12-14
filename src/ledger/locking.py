"""The one order every writer takes its row locks in.

See docs/accounting.md#concurrency-and-locking. The order is import jobs, then
operations, accounts and lots, each sorted by ID. Two writers that lock rows in one
order never deadlock: the second waits for the first to commit, then reads what it
committed.
"""

from collections.abc import Collection
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.catalog.tables import accounts
from src.ledger.core.commands import OperationType
from src.ledger.tables import lots, operations


@dataclass(frozen=True, slots=True)
class LockedOperation:
    """What a correction reads of the operation it locks."""

    current_revision: int
    type: OperationType


async def lock_operation(
    session: AsyncSession, operation_id: UUID
) -> LockedOperation | None:
    """Lock the operation a correction replaces until the transaction ends, and read
    it. None for one the owner doesn't have.

    A second correction of it waits here, then reads the revision the first one
    committed.
    """
    row = (
        await session.execute(
            select(operations.c.current_revision, operations.c.type)
            .where(operations.c.id == operation_id)
            # SQLAlchemy's name for FOR NO KEY UPDATE.
            .with_for_update(key_share=True)
        )
    ).one_or_none()
    return None if row is None else LockedOperation(row.current_revision, row.type)


async def lock_for_posting(
    session: AsyncSession,
    account_ids: Collection[UUID],
    lot_ids: Collection[UUID] = (),
) -> None:
    """Lock the accounts a posting writes legs at until the transaction ends, then
    the lots a correction touches.

    ``FOR NO KEY UPDATE`` makes two postings at one account take turns, and a
    change of an opening day, which locks ``FOR UPDATE``, waits for both. It leaves
    the ``KEY SHARE`` locks that foreign-key checks take free.
    """
    await session.execute(
        select(accounts.c.id)
        .where(accounts.c.id.in_(account_ids))
        .order_by(accounts.c.id)
        .with_for_update(key_share=True)
    )
    if lot_ids:
        await session.execute(
            select(lots.c.id)
            .where(lots.c.id.in_(lot_ids))
            .order_by(lots.c.id)
            .with_for_update(key_share=True)
        )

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


async def lock_operations(
    session: AsyncSession, operation_ids: Collection[UUID]
) -> dict[UUID, LockedOperation]:
    """Lock the operations until the transaction ends, in ID order, and read each one
    the owner has: the one a correction replaces, and the one a charge relates to.

    A second correction of an operation waits here, then reads the revision the
    first one committed. A charge and its related operation's correction take turns
    too, so a charge books a component of the current revision, and two charges
    never book one component.
    """
    if not operation_ids:
        return {}
    rows = await session.execute(
        select(operations.c.id, operations.c.current_revision, operations.c.type)
        .where(operations.c.id.in_(operation_ids))
        .order_by(operations.c.id)
        # SQLAlchemy's name for FOR NO KEY UPDATE.
        .with_for_update(key_share=True)
    )
    return {row.id: LockedOperation(row.current_revision, row.type) for row in rows}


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

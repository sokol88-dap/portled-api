"""The one order every writer takes its row locks in.

See docs/accounting.md#concurrency-and-locking. The order is import jobs, then
operations, accounts and lots, each sorted by ID. Two writers that lock rows in one
order never deadlock: the second waits for the first to commit, then reads what it
committed.
"""

from collections.abc import Collection
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.catalog.tables import accounts


async def lock_for_posting(
    session: AsyncSession, account_ids: Collection[UUID]
) -> None:
    """Lock the accounts a posting writes legs at until the transaction ends.

    ``FOR NO KEY UPDATE`` makes two postings at one account take turns, and a
    change of an opening day, which locks ``FOR UPDATE``, waits for both. It leaves
    the ``KEY SHARE`` locks that foreign-key checks take free.
    """
    await session.execute(
        select(accounts.c.id)
        .where(accounts.c.id.in_(account_ids))
        .order_by(accounts.c.id)
        # SQLAlchemy's name for FOR NO KEY UPDATE.
        .with_for_update(key_share=True)
    )

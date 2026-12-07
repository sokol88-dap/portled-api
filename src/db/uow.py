"""The unit of work, the only way to get a database session
(docs/data-model.md#owner-context-per-transaction)."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.common.ids import OwnerId

# portled.current_owner_id() reads this setting, and every row policy compares
# against it. Empty means no owner.
OWNER_CONTEXT = "app.owner_id"
NO_OWNER = ""


class UnitOfWork:
    """Opens transactions whose owner context is set before the first query.

    The context is set with ``set_config(..., true)``, so it ends with the
    transaction. A pooled connection reused for the next transaction carries no
    owner over.
    """

    def __init__(self, engine: AsyncEngine) -> None:
        self._sessionmaker = async_sessionmaker(engine)

    @asynccontextmanager
    async def owner_transaction(
        self, owner_id: OwnerId
    ) -> AsyncGenerator[AsyncSession]:
        """A transaction that sees and writes only ``owner_id``'s private rows."""
        async with self._transaction(str(owner_id)) as session:
            yield session

    @asynccontextmanager
    async def system_transaction(self) -> AsyncGenerator[AsyncSession]:
        """A transaction with no owner: it sees no private rows, and every write
        to one fails.

        The empty owner is set explicitly, so the transaction has no owner even
        if a connection somehow carries one.
        """
        async with self._transaction(NO_OWNER) as session:
            yield session

    @asynccontextmanager
    async def _transaction(self, owner: str) -> AsyncGenerator[AsyncSession]:
        async with self._sessionmaker() as session, session.begin():
            await session.execute(select(func.set_config(OWNER_CONTEXT, owner, True)))
            yield session

"""The unit of work, the only way to get a database session."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.common.ids import OwnerId

# Every row policy compares against this setting. Empty means no owner.
OWNER_CONTEXT = "app.owner_id"
NO_OWNER = ""

# READ COMMITTED gives each statement the database as it is then committed. A
# REPEATABLE READ transaction gives all its statements the state its first one saw,
# so a read that takes several statements sees one committed state.
type Isolation = Literal["READ COMMITTED", "REPEATABLE READ"]


class UnitOfWork:
    """Transactions whose owner context is set first and ends with the transaction,
    so a pooled connection carries no owner over."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._sessionmaker = async_sessionmaker(engine)

    @asynccontextmanager
    async def owner_transaction(
        self, owner_id: OwnerId, *, isolation: Isolation = "READ COMMITTED"
    ) -> AsyncGenerator[AsyncSession]:
        """``REPEATABLE READ`` is for a read that takes several statements: a write
        in it could fail where another transaction changed the same rows."""
        async with self._transaction(str(owner_id), isolation) as session:
            yield session

    @asynccontextmanager
    async def system_transaction(self) -> AsyncGenerator[AsyncSession]:
        """No owner: it sees no private rows, and every write to one fails."""
        async with self._transaction(NO_OWNER, "READ COMMITTED") as session:
            yield session

    @asynccontextmanager
    async def _transaction(
        self, owner: str, isolation: Isolation
    ) -> AsyncGenerator[AsyncSession]:
        async with self._sessionmaker() as session, session.begin():
            # Set before the first statement, which begins the transaction.
            await session.connection(execution_options={"isolation_level": isolation})
            await session.execute(select(func.set_config(OWNER_CONTEXT, owner, True)))
            yield session

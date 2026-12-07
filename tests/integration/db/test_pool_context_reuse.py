"""A pooled connection carries no owner context from one transaction to the next
(docs/data-model.md#owner-context-per-transaction).

Every test runs on ``single_connection_engine``, so its transactions share one
server session, as consecutive requests can in production.
"""

from typing import TYPE_CHECKING
from uuid import UUID

import pytest
from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.auth.tables import users
from src.catalog.tables import owner_settings
from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import MakeUser

SERVER_SESSION = select(func.pg_backend_pid())
CURRENT_OWNER = select(func.portled.current_owner_id())


async def visible_owners(session: AsyncSession) -> tuple[list[UUID], list[UUID]]:
    """The owners of every ``users`` and ``owner_settings`` row the session sees,
    read without a ``WHERE`` clause."""
    return (
        list(await session.scalars(select(users.c.id))),
        list(await session.scalars(select(owner_settings.c.owner_id))),
    )


async def run_a_transaction_as(uow: UnitOfWork, owner: OwnerId) -> None:
    """Leave ``owner``'s context behind on the connection, if anything could."""
    async with uow.owner_transaction(owner) as session:
        assert await session.scalar(CURRENT_OWNER) == owner


@pytest.fixture
def uow(single_connection_engine: AsyncEngine) -> UnitOfWork:
    return UnitOfWork(single_connection_engine)


async def test_alice_then_boris_then_no_owner_see_only_their_own_rows(
    uow: UnitOfWork, make_user: MakeUser
) -> None:
    alice, boris = await make_user("alice"), await make_user("boris")
    server_sessions: list[int | None] = []
    seen: list[tuple[list[UUID], list[UUID]]] = []

    for transaction in (
        uow.owner_transaction(alice),
        uow.owner_transaction(boris),
        uow.system_transaction(),
    ):
        async with transaction as session:
            server_sessions.append(await session.scalar(SERVER_SESSION))
            seen.append(await visible_owners(session))

    assert len(set(server_sessions)) == 1
    assert seen == [([alice], [alice]), ([boris], [boris]), ([], [])]


async def test_a_connection_back_in_the_pool_has_no_owner(
    uow: UnitOfWork, single_connection_engine: AsyncEngine, make_user: MakeUser
) -> None:
    await run_a_transaction_as(uow, await make_user("alice"))

    async with single_connection_engine.connect() as connection:
        owner = await connection.scalar(CURRENT_OWNER)

    assert owner is None


async def test_after_alice_a_transaction_without_an_owner_cannot_insert(
    uow: UnitOfWork, make_user: MakeUser
) -> None:
    await run_a_transaction_as(uow, await make_user("alice"))

    with pytest.raises(ProgrammingError, match="violates row-level security policy"):
        async with uow.system_transaction() as session:
            await session.execute(insert(users).values(id=new_id()))


async def test_after_alice_a_transaction_without_an_owner_cannot_update(
    uow: UnitOfWork, make_user: MakeUser
) -> None:
    alice = await make_user("alice")
    await run_a_transaction_as(uow, alice)

    async with uow.system_transaction() as session:
        changed = (
            await session.scalars(
                update(users)
                .where(users.c.id == alice)
                .values(status="disabled")
                .returning(users.c.id)
            )
        ).all()

    assert changed == []

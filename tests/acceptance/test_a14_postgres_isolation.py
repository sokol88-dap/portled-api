"""A14: isolation in PostgreSQL, under the runtime roles (spec §8).

Covered: a ``SELECT`` with no ``WHERE`` clause, writes for another owner, an
empty owner context, and one pooled connection reused for Alice, Boris and no
owner. Not covered yet: a movement that references a foreign account (step 2.1)
and consecutive jobs for two owners on the worker role (step 3.2).
"""

from typing import TYPE_CHECKING
from uuid import UUID

import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.auth.tables import users
from src.catalog.tables import owner_settings
from src.common.ids import new_id
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import MakeUser

RLS_VIOLATION = "violates row-level security policy"


async def visible_owners(session: AsyncSession) -> tuple[list[UUID], list[UUID]]:
    """The owners of every private row the session sees, read with no ``WHERE``."""
    return (
        list(await session.scalars(select(users.c.id))),
        list(await session.scalars(select(owner_settings.c.owner_id))),
    )


async def test_a_select_without_where_returns_only_the_owners_rows(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    alice, boris = await make_user("alice"), await make_user("boris")

    async with api_uow.owner_transaction(alice) as session:
        seen_by_alice = await visible_owners(session)
    async with api_uow.owner_transaction(boris) as session:
        seen_by_boris = await visible_owners(session)

    assert seen_by_alice == ([alice], [alice])
    assert seen_by_boris == ([boris], [boris])


async def test_alice_cannot_insert_a_row_for_boris(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    alice = await make_user("alice")

    with pytest.raises(ProgrammingError, match=RLS_VIOLATION):
        async with api_uow.owner_transaction(alice) as session:
            await session.execute(insert(users).values(id=new_id()))


async def test_alice_cannot_move_her_row_to_boris(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    alice, boris = await make_user("alice"), await make_user("boris")

    with pytest.raises(ProgrammingError, match=RLS_VIOLATION):
        async with api_uow.owner_transaction(alice) as session:
            await session.execute(
                update(owner_settings)
                .where(owner_settings.c.owner_id == alice)
                .values(owner_id=boris)
            )


async def test_an_owner_cannot_change_another_owners_row(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    alice, boris = await make_user("alice"), await make_user("boris")

    async with api_uow.owner_transaction(alice) as session:
        changed = (
            await session.scalars(
                update(users)
                .where(users.c.id == boris)
                .values(status="disabled")
                .returning(users.c.id)
            )
        ).all()

    assert changed == []


async def test_with_no_owner_a_select_returns_no_rows(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    await make_user("alice")

    async with api_uow.system_transaction() as session:
        seen = await visible_owners(session)

    assert seen == ([], [])


async def test_with_no_owner_a_write_fails(api_uow: UnitOfWork) -> None:
    with pytest.raises(ProgrammingError, match=RLS_VIOLATION):
        async with api_uow.system_transaction() as session:
            await session.execute(insert(users).values(id=new_id()))


async def test_a_pooled_connection_serves_alice_boris_and_no_owner_without_leaking(
    single_connection_engine: AsyncEngine, make_user: MakeUser
) -> None:
    uow = UnitOfWork(single_connection_engine)
    alice, boris = await make_user("alice"), await make_user("boris")
    seen: list[tuple[list[UUID], list[UUID]]] = []

    for transaction in (
        uow.owner_transaction(alice),
        uow.owner_transaction(boris),
        uow.system_transaction(),
    ):
        async with transaction as session:
            seen.append(await visible_owners(session))

    assert seen == [([alice], [alice]), ([boris], [boris]), ([], [])]

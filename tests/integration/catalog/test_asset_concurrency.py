"""An owner's assets under concurrent transactions: a read sees a change whole or
not at all, and two changes that swap identifiers both get 409
(docs/api.md#assets)."""

import asyncio
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING
from uuid import UUID

import pytest
from sqlalchemy import Connection, event
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.util import await_

from src.catalog import schemas, service
from src.catalog.repository import Asset, Identifier
from src.common.errors import AssetIdentifierExists
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import MakeUser

# Synthetic ISINs with valid check digits.
ISIN = "XS0000000017"
OTHER_ISIN = "XS0000000025"
RACES = 20

type Read = Callable[[UnitOfWork, OwnerId, Asset], Awaitable[list[Asset]]]


async def register(uow: UnitOfWork, owner: OwnerId, name: str, isin: str) -> Asset:
    new = schemas.NewAsset.model_validate(
        {
            "class": "security",
            "name": name,
            "identifiers": [{"scheme": "isin", "value": isin}],
        }
    )
    return await service.create_asset(uow, owner, new)


async def give_isin(
    uow: UnitOfWork, owner: OwnerId, asset_id: UUID, isin: str, name: str | None = None
) -> Asset:
    """Replace the asset's identifiers with ``isin``, and rename it if ``name`` is
    given."""
    changes = schemas.AssetChanges.model_validate(
        {
            "identifiers": [{"scheme": "isin", "value": isin}],
            **({} if name is None else {"name": name}),
        }
    )
    return await service.change_asset(uow, owner, asset_id, changes)


@contextmanager
def after_the_first_asset_query(
    engine: AsyncEngine, action: Callable[[], Awaitable[object]]
) -> Generator[None]:
    """Run ``action`` once, in a transaction of its own, as soon as the first
    statement on ``engine`` that reads ``portled.assets`` has run, before the
    transaction that sent it goes on.

    An event handler is synchronous. ``await_`` holds the transaction where it
    is until ``action`` is done.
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
        if not ran and "portled.assets" in statement:
            ran = True
            await_(action())

    # An async engine's events are those of the sync engine it wraps.
    event.listen(engine.sync_engine, "after_cursor_execute", run_once)
    try:
        yield
    finally:
        event.remove(engine.sync_engine, "after_cursor_execute", run_once)


async def get(uow: UnitOfWork, owner: OwnerId, asset: Asset) -> list[Asset]:
    return [await service.get_asset(uow, owner, asset.id)]


async def search_by_isin(uow: UnitOfWork, owner: OwnerId, _asset: Asset) -> list[Asset]:
    filters = schemas.AssetFilters.model_validate({"identifier": ISIN})
    return await service.list_assets(uow, owner, filters)


@pytest.mark.parametrize("read", [get, search_by_isin], ids=["get", "search"])
async def test_a_read_sees_a_change_made_while_it_runs_whole_or_not_at_all(
    api_engine: AsyncEngine, api_uow: UnitOfWork, make_user: MakeUser, read: Read
) -> None:
    owner = await make_user("alice")
    before = await register(api_uow, owner, "Share S", ISIN)

    async def rename_and_reidentify() -> Asset:
        return await give_isin(
            api_uow, owner, before.id, OTHER_ISIN, name="Share S, renamed"
        )

    with after_the_first_asset_query(api_engine, rename_and_reidentify):
        seen = await read(api_uow, owner, before)

    assert seen == [before]
    # The change did run while the read was under way, and committed.
    assert await service.get_asset(api_uow, owner, before.id) == replace(
        before,
        name="Share S, renamed",
        identifiers=(Identifier(scheme="isin", value=OTHER_ISIN),),
    )


async def swap_at_once(
    uow: UnitOfWork, owner: OwnerId, first: Asset, second: Asset
) -> dict[UUID, UUID]:
    """Give ``first`` the ISIN of ``second`` and ``second`` the ISIN of ``first``,
    in two transactions at once, each in a task of its own. Returns, by asset, the
    asset that each one's ``409`` names. A change that ends any other way is
    missing."""
    barrier = asyncio.Barrier(2)
    holders: dict[UUID, UUID] = {}

    async def take_isin(asset: Asset, isin: str) -> None:
        await barrier.wait()
        try:
            await give_isin(uow, owner, asset.id, isin)
        except AssetIdentifierExists as conflict:
            holders[asset.id] = conflict.asset_id

    await asyncio.gather(take_isin(first, OTHER_ISIN), take_isin(second, ISIN))
    return holders


async def test_two_changes_that_swap_identifiers_both_get_409(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    for attempt in range(RACES):
        owner = await make_user(f"swapper-{attempt}")
        first = await register(api_uow, owner, "Share S", ISIN)
        second = await register(api_uow, owner, "Bond B", OTHER_ISIN)

        holders = await swap_at_once(api_uow, owner, first, second)

        assert holders == {first.id: second.id, second.id: first.id}, f"race {attempt}"
        unchanged = [
            await service.get_asset(api_uow, owner, asset.id)
            for asset in (first, second)
        ]
        assert unchanged == [first, second], f"race {attempt}"

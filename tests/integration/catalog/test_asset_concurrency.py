"""An owner's assets under concurrent transactions: a read sees a change whole or
not at all, and two changes that swap identifiers both get 409
(docs/api.md#assets)."""

import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING
from uuid import UUID

import pytest
from sqlalchemy import Connection, Engine, event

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

type Read = Callable[[UnitOfWork, OwnerId, Asset], list[Asset]]


def register(uow: UnitOfWork, owner: OwnerId, name: str, isin: str) -> Asset:
    new = schemas.NewAsset.model_validate(
        {
            "class": "security",
            "name": name,
            "identifiers": [{"scheme": "isin", "value": isin}],
        }
    )
    return service.create_asset(uow, owner, new)


def give_isin(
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
    return service.change_asset(uow, owner, asset_id, changes)


@contextmanager
def after_the_first_asset_query(
    engine: Engine, action: Callable[[], None]
) -> Generator[None]:
    """Run ``action`` once, in a transaction of its own, as soon as the first
    statement on ``engine`` that reads ``portled.assets`` has run, before the
    transaction that sent it goes on."""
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
            action()

    event.listen(engine, "after_cursor_execute", run_once)
    try:
        yield
    finally:
        event.remove(engine, "after_cursor_execute", run_once)


def get(uow: UnitOfWork, owner: OwnerId, asset: Asset) -> list[Asset]:
    return [service.get_asset(uow, owner, asset.id)]


def search_by_isin(uow: UnitOfWork, owner: OwnerId, _asset: Asset) -> list[Asset]:
    filters = schemas.AssetFilters.model_validate({"identifier": ISIN})
    return service.list_assets(uow, owner, filters)


@pytest.mark.parametrize("read", [get, search_by_isin], ids=["get", "search"])
def test_a_read_sees_a_change_made_while_it_runs_whole_or_not_at_all(
    api_engine: Engine, api_uow: UnitOfWork, make_user: MakeUser, read: Read
) -> None:
    owner = make_user("alice")
    before = register(api_uow, owner, "Share S", ISIN)

    def rename_and_reidentify() -> None:
        give_isin(api_uow, owner, before.id, OTHER_ISIN, name="Share S, renamed")

    with after_the_first_asset_query(api_engine, rename_and_reidentify):
        seen = read(api_uow, owner, before)

    assert seen == [before]
    # The change did run while the read was under way, and committed.
    assert service.get_asset(api_uow, owner, before.id) == replace(
        before,
        name="Share S, renamed",
        identifiers=(Identifier(scheme="isin", value=OTHER_ISIN),),
    )


def swap_at_once(
    uow: UnitOfWork, owner: OwnerId, first: Asset, second: Asset
) -> dict[UUID, UUID]:
    """Give ``first`` the ISIN of ``second`` and ``second`` the ISIN of ``first``,
    in two transactions at once. Returns, by asset, the asset that each one's
    ``409`` names. A change that ends any other way is missing."""
    barrier = threading.Barrier(2)
    holders: dict[UUID, UUID] = {}

    def take_isin(asset: Asset, isin: str) -> None:
        barrier.wait()
        try:
            give_isin(uow, owner, asset.id, isin)
        except AssetIdentifierExists as conflict:
            holders[asset.id] = conflict.asset_id

    threads = [
        threading.Thread(target=take_isin, args=(first, OTHER_ISIN)),
        threading.Thread(target=take_isin, args=(second, ISIN)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return holders


def test_two_changes_that_swap_identifiers_both_get_409(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    for attempt in range(RACES):
        owner = make_user(f"swapper-{attempt}")
        first = register(api_uow, owner, "Share S", ISIN)
        second = register(api_uow, owner, "Bond B", OTHER_ISIN)

        holders = swap_at_once(api_uow, owner, first, second)

        assert holders == {first.id: second.id, second.id: first.id}, f"race {attempt}"
        unchanged = [
            service.get_asset(api_uow, owner, asset.id) for asset in (first, second)
        ]
        assert unchanged == [first, second], f"race {attempt}"

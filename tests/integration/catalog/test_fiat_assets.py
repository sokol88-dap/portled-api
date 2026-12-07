"""Fiat assets: each owner gets one per currency, created on first use by
``ensure_fiat_assets``, however many requests need it at once
(docs/data-model.md#catalog)."""

import asyncio
import queue
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient

from src.catalog.repository import ensure_fiat_assets
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import IdentityProvider, MakeUser

ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
WALLET = {"kind": "wallet", "label": "Wallet", "tracking_mode": "ledger"}
RACES = 20
RACERS = 4


def created(response: httpx2.Response) -> dict[str, object]:
    assert response.status_code == 201, response.text
    body: dict[str, object] = response.json()
    return body


def fiat_assets(client: TestClient, headers: dict[str, str]) -> list[dict[str, object]]:
    response = client.get(ASSETS, params={"class": "fiat"}, headers=headers)
    assert response.status_code == 200, response.text
    found: list[dict[str, object]] = response.json()
    return found


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def boris(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("boris")


def test_an_accounts_currencies_get_fiat_assets(
    client: TestClient, alice: dict[str, str]
) -> None:
    created(
        client.post(
            ACCOUNTS, json={**WALLET, "currencies": ["USD", "GEL"]}, headers=alice
        )
    )

    found = fiat_assets(client, alice)

    assert found == [
        {
            "id": found[0]["id"],
            "class": "fiat",
            "name": "Lari",
            "fiat_code": "GEL",
            "identifiers": [],
        },
        {
            "id": found[1]["id"],
            "class": "fiat",
            "name": "US Dollar",
            "fiat_code": "USD",
            "identifiers": [],
        },
    ]


def test_a_currency_used_again_keeps_its_fiat_asset(
    client: TestClient, alice: dict[str, str]
) -> None:
    created(
        client.post(ACCOUNTS, json={**WALLET, "currencies": ["GEL"]}, headers=alice)
    )
    first = fiat_assets(client, alice)

    created(
        client.post(
            ACCOUNTS, json={**WALLET, "currencies": ["GEL", "USD"]}, headers=alice
        )
    )

    assert [asset["fiat_code"] for asset in fiat_assets(client, alice)] == [
        "GEL",
        "USD",
    ]
    assert fiat_assets(client, alice)[0] == first[0]


def test_each_owner_gets_fiat_assets_of_their_own(
    client: TestClient, alice: dict[str, str], boris: dict[str, str]
) -> None:
    for headers in (alice, boris):
        created(
            client.post(
                ACCOUNTS, json={**WALLET, "currencies": ["GEL"]}, headers=headers
            )
        )

    alices, boriss = fiat_assets(client, alice), fiat_assets(client, boris)

    assert len(alices) == len(boriss) == 1
    assert alices[0]["id"] != boriss[0]["id"]


def test_a_fiat_asset_is_found_by_its_currency_code(
    client: TestClient, alice: dict[str, str]
) -> None:
    created(
        client.post(ACCOUNTS, json={**WALLET, "currencies": ["GEL"]}, headers=alice)
    )

    found = client.get(ASSETS, params={"identifier": "gel"}, headers=alice).json()

    assert [asset["fiat_code"] for asset in found] == ["GEL"]


def test_a_currency_code_is_searched_for_in_ascii_letters_only(
    client: TestClient, alice: dict[str, str]
) -> None:
    """Upper case makes the long s an ASCII S, and no currency code has one."""
    created(
        client.post(ACCOUNTS, json={**WALLET, "currencies": ["USD"]}, headers=alice)
    )

    found = client.get(ASSETS, params={"identifier": "u\u017fd"}, headers=alice)

    assert found.json() == []


def test_a_refused_account_leaves_no_fiat_asset(
    client: TestClient, alice: dict[str, str]
) -> None:
    body = {**WALLET, "currencies": ["GEL", "ZZZ"]}

    response = client.post(ACCOUNTS, json=body, headers=alice)

    assert response.status_code == 422
    assert fiat_assets(client, alice) == []


def test_a_currency_listed_more_times_than_a_statement_takes_parameters_is_held_once(
    client: TestClient, alice: dict[str, str]
) -> None:
    """A statement takes at most 65,535 bind parameters. The codes reach the
    database as one array however many there are, so a long list can't break
    the lookup."""
    body = {**WALLET, "currencies": ["GEL"] * 65_536}

    account = created(client.post(ACCOUNTS, json=body, headers=alice))

    assert account["currencies"] == ["GEL"]
    assert [asset["fiat_code"] for asset in fiat_assets(client, alice)] == ["GEL"]


async def test_ensure_fiat_assets_returns_the_same_assets_each_time(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    owner = await make_user("alice")

    async with api_uow.owner_transaction(owner) as session:
        first = await ensure_fiat_assets(session, owner, ["GEL", "USD"])
    async with api_uow.owner_transaction(owner) as session:
        again = await ensure_fiat_assets(session, owner, ["USD", "ZZZ", "GEL"])

    assert sorted(first) == ["GEL", "USD"]
    assert again == first


def race(request: Callable[[], None]) -> None:
    """Run ``request`` in ``RACERS`` threads, which it releases together, as
    clients of the live server do."""
    threads = [threading.Thread(target=request) for _ in range(RACERS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


async def ensure_at_once(uow: UnitOfWork, owner: OwnerId) -> list[UUID | None]:
    """The fiat GEL asset that each of ``RACERS`` transactions of ``owner``
    gets, all at once. Each runs in a task of its own, on a connection of its
    own."""
    barrier = asyncio.Barrier(RACERS)

    async def ensure() -> UUID | None:
        await barrier.wait()
        async with uow.owner_transaction(owner) as session:
            return (await ensure_fiat_assets(session, owner, ["GEL"])).get("GEL")

    return await asyncio.gather(*(ensure() for _ in range(RACERS)))


def open_accounts_at_once(
    live_server: str, headers: dict[str, str], currencies: list[str]
) -> list[int]:
    """The statuses of ``RACERS`` requests, sent at once, that each open an
    account of ``currencies``. Every other request lists them in reverse."""
    barrier = threading.Barrier(RACERS)
    orders: queue.SimpleQueue[list[str]] = queue.SimpleQueue()
    for racer in range(RACERS):
        orders.put(currencies if racer % 2 == 0 else currencies[::-1])
    statuses: list[int] = []

    def open_account() -> None:
        listed = orders.get()
        barrier.wait()
        response = httpx2.post(
            f"{live_server}{ACCOUNTS}",
            json={**WALLET, "currencies": listed},
            headers=headers,
        )
        statuses.append(response.status_code)

    race(open_account)
    return statuses


async def test_concurrent_transactions_ensure_one_fiat_asset(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    for attempt in range(RACES):
        owner = await make_user(f"racer-{attempt}")

        assets = await ensure_at_once(api_uow, owner)

        assert len(assets) == RACERS, f"race {attempt}"
        assert len(set(assets)) == 1, f"race {attempt}"
        assert None not in assets, f"race {attempt}"


def test_concurrent_requests_for_one_currency_make_one_fiat_asset(
    live_server: str, identity_provider: IdentityProvider
) -> None:
    for attempt in range(RACES):
        headers = identity_provider.bearer(f"racer-{attempt}")
        # The user exists before the race, which is about the fiat asset alone.
        httpx2.get(f"{live_server}/api/v1/auth/me", headers=headers)

        statuses = open_accounts_at_once(live_server, headers, ["GEL"])

        found = httpx2.get(
            f"{live_server}{ASSETS}", params={"class": "fiat"}, headers=headers
        ).json()
        assert statuses == [201] * RACERS, f"race {attempt}"
        assert [asset["fiat_code"] for asset in found] == ["GEL"], f"race {attempt}"


def test_concurrent_requests_for_two_currencies_make_one_fiat_asset_each(
    live_server: str, identity_provider: IdentityProvider
) -> None:
    for attempt in range(RACES):
        headers = identity_provider.bearer(f"pair-racer-{attempt}")
        httpx2.get(f"{live_server}/api/v1/auth/me", headers=headers)

        statuses = open_accounts_at_once(live_server, headers, ["GEL", "USD"])

        found = httpx2.get(
            f"{live_server}{ASSETS}", params={"class": "fiat"}, headers=headers
        ).json()
        assert statuses == [201] * RACERS, f"race {attempt}"
        assert [asset["fiat_code"] for asset in found] == ["GEL", "USD"], (
            f"race {attempt}"
        )

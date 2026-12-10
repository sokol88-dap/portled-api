"""Native holdings by account and asset (docs/api.md#ledger-and-portfolio)."""

from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from conftest import IdentityProvider

POSITIONS = "/api/v1/positions"
OPERATIONS = "/api/v1/operations"
ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"

type Json = dict[str, Any]


def created_id(response: httpx2.Response) -> str:
    assert response.status_code == 201, response.text
    id_: str = response.json()["id"]
    return id_


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def boris(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("boris")


def wallet(
    client: TestClient, headers: dict[str, str], opened_on: str | None = None
) -> str:
    body = {"kind": "wallet", "label": "Wallet", "tracking_mode": "ledger"}
    if opened_on is not None:
        body["opened_on"] = opened_on
    return created_id(client.post(ACCOUNTS, json=body, headers=headers))


def coin(client: TestClient, headers: dict[str, str], name: str = "Coin C") -> str:
    body = {"class": "crypto", "name": name}
    return created_id(client.post(ASSETS, json=body, headers=headers))


def cash(
    client: TestClient,
    headers: dict[str, str],
    account_id: str,
    asset_id: str,
    quantity: str,
    booked_on: str,
) -> None:
    kind = "cash_out" if quantity.startswith("-") else "cash_in"
    body = {
        "type": kind,
        "account_id": account_id,
        "asset_id": asset_id,
        "quantity": quantity.lstrip("-"),
        "booked_on": booked_on,
    }
    created_id(client.post(OPERATIONS, json=body, headers=headers))


def position(
    account_id: str,
    asset_id: str,
    quantity: str | None,
    history_status: str = "anchored",
) -> Json:
    return {
        "holder": {"kind": "account", "account_id": account_id},
        "asset_id": asset_id,
        "quantity": None if quantity is None else f"{Decimal(quantity):.18f}",
        "history_status": history_status,
    }


def positions(client: TestClient, headers: dict[str, str], **query: str) -> Json:
    response = client.get(POSITIONS, params=query, headers=headers)
    assert response.status_code == 200, response.text
    body: Json = response.json()
    return body


def test_a_position_counts_the_legs_up_to_the_end_of_as_of(
    client: TestClient, alice: dict[str, str]
) -> None:
    account, asset = wallet(client, alice, "2026-11-01"), coin(client, alice)
    cash(client, alice, account, asset, "10", "2026-11-02")
    cash(client, alice, account, asset, "-3", "2026-11-03")

    assert positions(client, alice, as_of="2026-11-02") == {
        "as_of": "2026-11-02",
        "positions": [position(account, asset, "10")],
    }
    assert positions(client, alice, as_of="2026-11-03")["positions"] == [
        position(account, asset, "7")
    ]


def test_a_balance_larger_than_one_stored_value_is_reported(
    client: TestClient, alice: dict[str, str]
) -> None:
    account, asset = wallet(client, alice), coin(client, alice)
    largest = "99999999999999999999"
    for _ in range(2):
        cash(client, alice, account, asset, largest, "2026-11-02")

    [held] = positions(client, alice, as_of="2026-11-02")["positions"]

    assert Decimal(held["quantity"]) == 2 * Decimal(largest)


def test_without_an_opening_date_a_position_is_unanchored(
    client: TestClient, alice: dict[str, str]
) -> None:
    account, asset = wallet(client, alice), coin(client, alice)
    cash(client, alice, account, asset, "10", "2026-11-02")

    assert positions(client, alice, as_of="2026-11-02")["positions"] == [
        position(account, asset, "10", "unanchored")
    ]


@pytest.mark.parametrize(
    ("opened_on", "history_status"),
    [("0001-01-01", "anchored"), (None, "unanchored")],
    ids=["opened-that-day", "no-opening-day"],
)
def test_legs_on_the_calendars_first_day_are_posted_and_counted(
    client: TestClient,
    alice: dict[str, str],
    opened_on: str | None,
    history_status: str,
) -> None:
    account, asset = wallet(client, alice, opened_on), coin(client, alice)
    cash(client, alice, account, asset, "10", "0001-01-01")
    cash(client, alice, account, asset, "-4", "2026-11-02")

    assert positions(client, alice, as_of="2026-11-02")["positions"] == [
        position(account, asset, "6", history_status)
    ]


def test_nothing_is_held_before_the_account_opens(
    client: TestClient, alice: dict[str, str]
) -> None:
    """A leg can't be dated before its account opens, so no position is either."""
    account, asset = wallet(client, alice, "2026-11-05"), coin(client, alice)
    cash(client, alice, account, asset, "10", "2026-11-05")

    assert positions(client, alice, as_of="2026-11-04")["positions"] == []
    assert positions(client, alice, as_of="2026-11-05")["positions"] == [
        position(account, asset, "10")
    ]


def test_a_snapshot_mode_account_is_not_valued_from_its_legs(
    client: TestClient, alice: dict[str, str]
) -> None:
    """Its balance comes from its observations (docs/accounting.md#snapshot-mode)."""
    pension = {"kind": "pension", "label": "Pension", "tracking_mode": "snapshot"}
    saved = created_id(client.post(ACCOUNTS, json=pension, headers=alice))
    account, asset = wallet(client, alice, "2026-11-01"), coin(client, alice)
    for holder in (saved, account):
        cash(client, alice, holder, asset, "10", "2026-11-02")

    assert positions(client, alice, as_of="2026-11-02")["positions"] == [
        position(account, asset, "10")
    ]


def test_positions_filter_by_account_and_asset(
    client: TestClient, alice: dict[str, str]
) -> None:
    first, second = (
        wallet(client, alice, "2026-11-01"),
        wallet(client, alice, "2026-11-01"),
    )
    coin_c, coin_d = coin(client, alice), coin(client, alice, "Coin D")
    for account in (first, second):
        for asset in (coin_c, coin_d):
            cash(client, alice, account, asset, "1", "2026-11-02")

    by_account = positions(client, alice, as_of="2026-11-02", account_id=second)
    by_asset = positions(client, alice, as_of="2026-11-02", asset_id=coin_d)

    assert by_account["positions"] == [
        position(second, coin_c, "1"),
        position(second, coin_d, "1"),
    ]
    assert by_asset["positions"] == [
        position(first, coin_d, "1"),
        position(second, coin_d, "1"),
    ]


def test_as_of_is_required(client: TestClient, alice: dict[str, str]) -> None:
    response = client.get(POSITIONS, headers=alice)

    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [
        {"path": "as_of", "reason": "missing"}
    ]


def test_another_owners_positions_are_never_shown(
    client: TestClient, alice: dict[str, str], boris: dict[str, str]
) -> None:
    account, asset = wallet(client, alice, "2026-11-01"), coin(client, alice)
    cash(client, alice, account, asset, "10", "2026-11-02")

    assert positions(client, boris, as_of="2026-11-02")["positions"] == []
    assert positions(client, boris, as_of="2026-11-02", account_id=account) == {
        "as_of": "2026-11-02",
        "positions": [],
    }

"""Postings that would leave a holding below zero (docs/accounting.md#invariants)."""

from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from conftest import IdentityProvider

OPERATIONS = "/api/v1/operations"
ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
DAY = "2026-11-02"
NEXT_DAY = "2026-11-03"

type Json = dict[str, Any]


def created_id(response: httpx2.Response) -> str:
    assert response.status_code == 201, response.text
    id_: str = response.json()["id"]
    return id_


def open_account(client: TestClient, headers: dict[str, str], **details: object) -> str:
    body = {
        "kind": "wallet",
        "label": "Current",
        "tracking_mode": "ledger",
        "currencies": ["GEL"],
        **details,
    }
    return created_id(client.post(ACCOUNTS, json=body, headers=headers))


def gel(client: TestClient, headers: dict[str, str]) -> str:
    found = client.get(ASSETS, params={"identifier": "GEL"}, headers=headers)
    id_: str = found.json()[0]["id"]
    return id_


def cash(kind: str, account_id: str, asset_id: str, quantity: str, on: str) -> Json:
    return {
        "type": kind,
        "account_id": account_id,
        "asset_id": asset_id,
        "quantity": quantity,
        "booked_on": on,
    }


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


def test_a_debit_beyond_the_balance_is_refused_and_posts_nothing(
    client: TestClient, alice: dict[str, str]
) -> None:
    bank = open_account(client, alice)
    lari = gel(client, alice)
    client.post(OPERATIONS, json=cash("cash_in", bank, lari, "10", DAY), headers=alice)

    refused = client.post(
        OPERATIONS, json=cash("cash_out", bank, lari, "15", NEXT_DAY), headers=alice
    )

    assert refused.status_code == 409, refused.text
    error = refused.json()["error"]
    shortfall = error.pop("shortfall")
    assert (error["reason"], error["fields"]) == ("insufficient_quantity", [])
    assert Decimal(shortfall.pop("quantity")) == Decimal(5)
    assert shortfall == {
        "holder": {"kind": "account", "account_id": bank},
        "asset_id": lari,
        "bucket": "available",
        "on": NEXT_DAY,
    }
    listed = client.get(OPERATIONS, params={"account_id": bank}, headers=alice)
    assert [item["type"] for item in listed.json()["items"]] == ["cash_in"]


@pytest.mark.parametrize(
    ("backdated", "refused"),
    [("4", None), ("7", ("2026-11-05", Decimal(1)))],
    ids=["covered", "short-later"],
)
def test_a_backdated_debit_is_checked_against_the_days_after_it(
    client: TestClient,
    alice: dict[str, str],
    backdated: str,
    refused: tuple[str, Decimal] | None,
) -> None:
    """The history before the debit's day is read as one total per bucket."""
    bank = open_account(client, alice, opened_on="2026-10-30")
    lari = gel(client, alice)
    for kind, quantity, on in [
        ("cash_in", "10", "2026-10-31"),
        ("cash_in", "2", "2026-11-01"),
        ("cash_out", "6", "2026-11-05"),
    ]:
        posted = client.post(
            OPERATIONS, json=cash(kind, bank, lari, quantity, on), headers=alice
        )
        assert posted.status_code == 201, posted.text

    response = client.post(
        OPERATIONS, json=cash("cash_out", bank, lari, backdated, DAY), headers=alice
    )

    if refused is None:
        assert response.status_code == 201, response.text
    else:
        shortfall = response.json()["error"]["shortfall"]
        assert (shortfall["on"], Decimal(shortfall["quantity"])) == refused


def test_fiat_at_an_account_that_allows_negative_may_go_below_zero(
    client: TestClient, alice: dict[str, str]
) -> None:
    overdraft = open_account(client, alice, allow_negative=True)

    response = client.post(
        OPERATIONS,
        json=cash("cash_out", overdraft, gel(client, alice), "15", DAY),
        headers=alice,
    )

    assert response.status_code == 201, response.text


def test_a_security_at_an_account_that_allows_negative_may_not(
    client: TestClient, alice: dict[str, str]
) -> None:
    margin = open_account(client, alice, allow_negative=True)
    share = {"class": "security", "name": "Share S"}
    asset = created_id(client.post(ASSETS, json=share, headers=alice))

    response = client.post(
        OPERATIONS, json=cash("cash_out", margin, asset, "1", DAY), headers=alice
    )

    assert response.status_code == 409, response.text
    assert response.json()["error"]["reason"] == "insufficient_quantity"


def test_a_snapshot_mode_account_takes_a_debit_for_its_records(
    client: TestClient, alice: dict[str, str]
) -> None:
    pension = open_account(
        client, alice, kind="pension", label="Pension", tracking_mode="snapshot"
    )

    response = client.post(
        OPERATIONS,
        json=cash("cash_out", pension, gel(client, alice), "15", DAY),
        headers=alice,
    )

    assert response.status_code == 201, response.text


def test_a_shortfall_larger_than_one_stored_value_is_still_named(
    client: TestClient, alice: dict[str, str]
) -> None:
    """Each leg is storable, but together they lack more than one leg can hold."""
    sender, receiver = open_account(client, alice), open_account(client, alice)
    coin = {"class": "crypto", "name": "Coin C"}
    asset = created_id(client.post(ASSETS, json=coin, headers=alice))
    largest = "99999999999999999999"
    transfer = {
        "type": "transfer",
        "from_account_id": sender,
        "to_account_id": receiver,
        "asset_id": asset,
        "quantity": largest,
        "sent_on": DAY,
        "received_on": DAY,
        "fees": [{"account_id": sender, "asset_id": asset, "quantity": largest}],
    }

    refused = client.post(OPERATIONS, json=transfer, headers=alice)

    assert refused.status_code == 409, refused.text
    shortfall = refused.json()["error"]["shortfall"]["quantity"]
    assert Decimal(shortfall) == 2 * Decimal(largest)

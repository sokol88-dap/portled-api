"""Manual quotes: prices and FX rates with their dates and sources (docs/api.md#ledger-and-portfolio)."""

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from conftest import IdentityProvider

QUOTES = "/api/v1/quotes"
ASSETS = "/api/v1/assets"
ACCOUNTS = "/api/v1/accounts"

type Json = dict[str, Any]


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def boris(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("boris")


@pytest.fixture
def share(client: TestClient, alice: dict[str, str]) -> str:
    body = {"class": "security", "name": "Share S"}
    created = client.post(ASSETS, json=body, headers=alice)
    assert created.status_code == 201, created.text
    asset_id: str = created.json()["id"]
    return asset_id


def price(asset_id: str, quoted_on: str, amount: str, currency: str = "EUR") -> Json:
    return {
        "asset_id": asset_id,
        "quote_currency": currency,
        "quoted_on": quoted_on,
        "price": amount,
        "source": "Exchange E closing price",
    }


def record(client: TestClient, headers: dict[str, str], body: Json) -> Json:
    response = client.post(QUOTES, json=body, headers=headers)
    assert response.status_code == 201, response.text
    recorded: Json = response.json()
    return recorded


def test_a_recorded_quote_is_returned_with_its_id_and_time(
    client: TestClient, alice: dict[str, str], share: str
) -> None:
    recorded = record(client, alice, price(share, "2026-10-30", "20.50"))

    assert recorded.keys() == {
        "id",
        "asset_id",
        "quote_currency",
        "quoted_on",
        "price",
        "source",
        "recorded_at",
    }
    assert (
        recorded["asset_id"],
        recorded["quote_currency"],
        recorded["quoted_on"],
        Decimal(recorded["price"]),
        recorded["source"],
    ) == (share, "EUR", "2026-10-30", Decimal("20.50"), "Exchange E closing price")
    assert datetime.fromisoformat(recorded["recorded_at"]).tzinfo is not None


def test_the_history_lists_each_series_by_day(
    client: TestClient, alice: dict[str, str], share: str
) -> None:
    later = record(client, alice, price(share, "2026-10-31", "21"))
    earlier = record(client, alice, price(share, "2026-10-30", "20"))
    in_usd = record(client, alice, price(share, "2026-10-30", "22", currency="USD"))

    listed = client.get(QUOTES, params={"asset_id": share}, headers=alice)

    assert listed.status_code == 200
    assert listed.json() == [earlier, later, in_usd]


@pytest.mark.parametrize(
    ("filters", "days"),
    [
        ({"quote_currency": "EUR"}, ["2026-10-29", "2026-10-30", "2026-10-31"]),
        ({"from_date": "2026-10-30"}, ["2026-10-30", "2026-10-31"]),
        ({"to_date": "2026-10-30"}, ["2026-10-29", "2026-10-30"]),
        ({"from_date": "2026-10-30", "to_date": "2026-10-30"}, ["2026-10-30"]),
        ({"quote_currency": "GEL"}, []),
    ],
    ids=["currency", "from", "to", "one-day", "another-currency"],
)
def test_the_filters_match_the_currency_and_both_bounds_count(
    client: TestClient,
    alice: dict[str, str],
    share: str,
    filters: dict[str, str],
    days: list[str],
) -> None:
    for day in ("2026-10-29", "2026-10-30", "2026-10-31"):
        record(client, alice, price(share, day, "20"))

    listed = client.get(QUOTES, params={"asset_id": share, **filters}, headers=alice)

    assert [entry["quoted_on"] for entry in listed.json()] == days


def test_an_fx_rate_is_a_fiat_assets_price_in_another_currency(
    client: TestClient, alice: dict[str, str]
) -> None:
    account: Json = {
        "kind": "wallet",
        "label": "Cash",
        "tracking_mode": "ledger",
        "currencies": ["USD"],
    }
    assert client.post(ACCOUNTS, json=account, headers=alice).status_code == 201
    [usd] = client.get(ASSETS, params={"identifier": "USD"}, headers=alice).json()

    recorded = record(
        client, alice, price(usd["id"], "2026-10-31", "2.70", currency="GEL")
    )

    assert recorded["asset_id"] == usd["id"]
    assert recorded["quote_currency"] == "GEL"


def test_a_currency_priced_in_itself_is_refused(
    client: TestClient, alice: dict[str, str]
) -> None:
    account: Json = {
        "kind": "wallet",
        "label": "Cash",
        "tracking_mode": "ledger",
        "currencies": ["USD"],
    }
    assert client.post(ACCOUNTS, json=account, headers=alice).status_code == 201
    [usd] = client.get(ASSETS, params={"identifier": "USD"}, headers=alice).json()

    response = client.post(
        QUOTES, json=price(usd["id"], "2026-10-31", "1", currency="USD"), headers=alice
    )

    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [
        {"path": "quote_currency", "reason": "same_currency"}
    ]


def rate(quote_currency: str, amount: str = "2.70", **names: str) -> Json:
    return {
        "quote_currency": quote_currency,
        "quoted_on": "2026-10-31",
        "price": amount,
        "source": "Rate of Bank A",
        **names,
    }


def test_a_rate_by_currency_is_the_one_by_its_fiat_asset(
    client: TestClient, alice: dict[str, str]
) -> None:
    by_currency = record(client, alice, rate("GEL", currency="USD"))
    [usd] = client.get(ASSETS, params={"class": "fiat"}, headers=alice).json()
    by_asset = record(client, alice, rate("GEL", asset_id=usd["id"]))

    own = {"id": None, "recorded_at": None}
    assert (usd["fiat_code"], by_currency["asset_id"]) == ("USD", usd["id"])
    assert {**by_asset, **own} == {**by_currency, **own}


@pytest.mark.parametrize(
    ("body", "fields"),
    [
        (
            rate("USD", "0"),
            [("asset_id", "missing"), ("price", "not_positive")],
        ),
        (
            rate("XYZ", "0", currency="XXZ"),
            [
                ("currency", "unknown_currency"),
                ("quote_currency", "unknown_currency"),
                ("price", "not_positive"),
            ],
        ),
        (
            rate("USD", "-1", currency="USD"),
            [("quote_currency", "same_currency"), ("price", "not_positive")],
        ),
    ],
    ids=["neither", "unknown-currencies", "priced-in-itself"],
)
def test_every_fault_of_a_quote_is_named_in_one_answer(
    client: TestClient,
    alice: dict[str, str],
    body: Json,
    fields: list[tuple[str, str]],
) -> None:
    response = client.post(QUOTES, json=body, headers=alice)

    assert response.status_code == 422, response.text
    assert response.json()["error"]["fields"] == [
        {"path": path, "reason": reason} for path, reason in fields
    ]
    assert client.get(ASSETS, headers=alice).json() == []


def test_a_quote_naming_both_an_asset_and_a_currency_is_refused(
    client: TestClient, alice: dict[str, str], share: str
) -> None:
    body = rate("XYZ", asset_id=share, currency="USD")

    response = client.post(QUOTES, json=body, headers=alice)

    assert response.status_code == 422, response.text
    assert response.json()["error"]["fields"] == [
        {"path": "asset_id", "reason": "ambiguous_asset"},
        {"path": "quote_currency", "reason": "unknown_currency"},
    ]


def test_boris_gets_404_for_a_quote_of_alices_asset(
    client: TestClient, boris: dict[str, str], share: str
) -> None:
    response = client.post(QUOTES, json=price(share, "2026-10-31", "20"), headers=boris)

    assert response.status_code == 404
    assert response.json()["error"]["reason"] == "not_found"


def test_boris_lists_none_of_alices_quotes(
    client: TestClient, alice: dict[str, str], boris: dict[str, str], share: str
) -> None:
    record(client, alice, price(share, "2026-10-31", "20"))

    listed = client.get(QUOTES, headers=boris)

    assert listed.json() == []


def test_an_unknown_quote_currency_is_refused(
    client: TestClient, alice: dict[str, str], share: str
) -> None:
    response = client.post(
        QUOTES, json=price(share, "2026-10-31", "20", currency="XYZ"), headers=alice
    )

    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [
        {"path": "quote_currency", "reason": "unknown_currency"}
    ]


@pytest.mark.parametrize("amount", ["0", "-1.5"])
def test_a_price_must_be_above_zero(
    client: TestClient, alice: dict[str, str], share: str, amount: str
) -> None:
    response = client.post(
        QUOTES, json=price(share, "2026-10-31", amount), headers=alice
    )

    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [
        {"path": "price", "reason": "not_positive"}
    ]


def test_the_quotes_need_an_access_token(client: TestClient) -> None:
    response = client.get(QUOTES)

    assert response.status_code == 401

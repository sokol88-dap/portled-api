"""The portfolio summary: holdings valued in one currency, with what is missing
(docs/accounting.md#valuation-and-report-currency)."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from conftest import IdentityProvider

SUMMARY = "/api/v1/portfolio/summary"
QUOTES = "/api/v1/quotes"
INSTITUTIONS = "/api/v1/institutions"
ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
OPERATIONS = "/api/v1/operations"
DAY = "2026-10-01"
AS_OF = "2026-10-31"

type Json = dict[str, Any]


def created_id(response: httpx2.Response) -> str:
    assert response.status_code == 201, response.text
    id_: str = response.json()["id"]
    return id_


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@dataclass(frozen=True, slots=True)
class Brokers:
    """Alice's shares and euros at Broker B, in Cyprus, and an account at Broker C,
    in Georgia."""

    client: TestClient
    headers: dict[str, str]
    broker_b: str
    broker_c: str
    institution_b: str
    share: str
    eur: str

    def post(self, path: str, body: Json) -> str:
        return created_id(self.client.post(path, json=body, headers=self.headers))

    def quote(
        self, asset_id: str, currency: str, price: str, quoted_on: str = DAY
    ) -> Json:
        body = {
            "asset_id": asset_id,
            "quote_currency": currency,
            "quoted_on": quoted_on,
            "price": price,
            "source": "manual",
        }
        response = self.client.post(QUOTES, json=body, headers=self.headers)
        assert response.status_code == 201, response.text
        recorded: Json = response.json()
        return recorded

    def summary(self, **params: str) -> Json:
        response = self.client.get(
            SUMMARY, params={"as_of": AS_OF, **params}, headers=self.headers
        )
        assert response.status_code == 200, response.text
        found: Json = response.json()
        return found


@pytest.fixture
def brokers(client: TestClient, alice: dict[str, str]) -> Brokers:
    def post(path: str, body: Json) -> str:
        return created_id(client.post(path, json=body, headers=alice))

    def brokerage(label: str, institution: str) -> str:
        return post(
            ACCOUNTS,
            {
                "kind": "brokerage",
                "label": label,
                "tracking_mode": "ledger",
                "institution_id": institution,
                "currencies": ["EUR"],
            },
        )

    broker_b = post(
        INSTITUTIONS, {"name": "Broker B", "type": "broker", "country": "CY"}
    )
    broker_c = post(
        INSTITUTIONS, {"name": "Broker C", "type": "broker", "country": "GE"}
    )
    account_b, account_c = (
        brokerage("Broker B", broker_b),
        brokerage("Broker C", broker_c),
    )
    share = post(ASSETS, {"class": "security", "name": "Share S"})
    [eur] = client.get(ASSETS, params={"identifier": "EUR"}, headers=alice).json()
    for asset_id, quantity in ((share, "10"), (eur["id"], "50")):
        post(
            OPERATIONS,
            {
                "type": "cash_in",
                "account_id": account_b,
                "asset_id": asset_id,
                "quantity": quantity,
                "booked_on": DAY,
            },
        )
    return Brokers(client, alice, account_b, account_c, broker_b, share, eur["id"])


def test_a_security_quoted_in_another_currency_is_valued_through_one_fx_step(
    brokers: Brokers,
) -> None:
    price = brokers.quote(brokers.share, "EUR", "20")
    rate = brokers.quote(brokers.eur, "USD", "1.10")

    summary = brokers.summary(currency="USD")

    assert (summary["as_of"], summary["currency"]) == (AS_OF, "USD")
    assert summary["known_total"] == "275.00"
    assert summary["available_known_total"] == "275.00"
    assert summary["coverage"] == "complete"
    assert summary["unvalued"] == []
    assert summary["quotes_used"] == sorted(
        (
            {key: quote[key] for key in ("asset_id", "quote_currency", "price")}
            | {"date": quote["quoted_on"], "source": quote["source"]}
            for quote in (price, rate)
        ),
        key=lambda used: (used["asset_id"], used["quote_currency"]),
    )
    assert "groups" not in summary


def test_the_latest_quote_on_or_before_the_day_values_the_holding(
    brokers: Brokers,
) -> None:
    brokers.quote(brokers.share, "EUR", "18")
    latest = brokers.quote(brokers.share, "EUR", "20", quoted_on="2026-10-15")
    brokers.quote(brokers.share, "EUR", "25", quoted_on="2026-11-01")

    summary = brokers.summary(currency="EUR")

    assert summary["known_total"] == "250.00"
    assert [used["date"] for used in summary["quotes_used"]] == [latest["quoted_on"]]


def test_the_latest_quote_wins_though_only_an_earlier_one_converts(
    brokers: Brokers,
) -> None:
    brokers.quote(brokers.share, "USD", "22", quoted_on="2026-10-15")
    brokers.quote(brokers.share, "EUR", "20", quoted_on="2026-10-20")

    summary = brokers.summary(currency="USD")

    assert summary["known_total"] == "0.00"
    assert {(entry["asset_id"], entry["reason"]) for entry in summary["unvalued"]} == {
        (brokers.share, "missing_fx_rate"),
        (brokers.eur, "missing_fx_rate"),
    }
    assert summary["quotes_used"] == []


def test_a_security_without_a_price_is_listed_as_unvalued(brokers: Brokers) -> None:
    summary = brokers.summary(currency="EUR")

    assert summary["known_total"] == "50.00"
    assert summary["coverage"] == "partial"
    assert summary["unvalued"] == [
        {
            "account_id": brokers.broker_b,
            "operation_id": None,
            "asset_id": brokers.share,
            "reason": "missing_price",
        }
    ]


def test_a_price_without_a_rate_into_the_report_currency_is_listed_as_unvalued(
    brokers: Brokers,
) -> None:
    brokers.quote(brokers.share, "EUR", "20")

    summary = brokers.summary(currency="GEL")

    assert summary["known_total"] == "0.00"
    assert summary["coverage"] == "partial"
    assert [(entry["asset_id"], entry["reason"]) for entry in summary["unvalued"]] == [
        (asset_id, "missing_fx_rate")
        for asset_id in sorted([brokers.share, brokers.eur])
    ]
    assert summary["quotes_used"] == []


def test_units_in_transit_are_valued_and_named_by_their_transfer(
    brokers: Brokers,
) -> None:
    transfer = brokers.post(
        OPERATIONS,
        {
            "type": "transfer",
            "from_account_id": brokers.broker_b,
            "to_account_id": brokers.broker_c,
            "asset_id": brokers.share,
            "quantity": "4",
            "sent_on": DAY,
        },
    )

    summary = brokers.summary(currency="EUR")

    assert summary["known_total"] == "50.00"
    assert {
        (entry["account_id"], entry["operation_id"], entry["reason"])
        for entry in summary["unvalued"]
    } == {
        (brokers.broker_b, None, "missing_price"),
        (None, transfer, "missing_price"),
    }


def test_blocked_units_count_once_and_lower_only_the_available_total(
    brokers: Brokers,
) -> None:
    brokers.quote(brokers.share, "EUR", "20")
    brokers.post(
        OPERATIONS,
        {
            "type": "restrict",
            "account_id": brokers.broker_b,
            "asset_id": brokers.share,
            "quantity": "3",
            "on": DAY,
            "evidence": "Broker B statement",
        },
    )

    summary = brokers.summary(currency="EUR")

    assert summary["known_total"] == "250.00"
    assert summary["available_known_total"] == "190.00"


@pytest.mark.parametrize(
    ("group_by", "keys"),
    [
        ("account_kind", ["brokerage"]),
        ("country", ["CY"]),
        ("currency", ["EUR"]),
    ],
)
def test_the_groups_total_the_holdings_of_each_key(
    brokers: Brokers, group_by: str, keys: list[str]
) -> None:
    brokers.quote(brokers.share, "EUR", "20")

    summary = brokers.summary(currency="EUR", group_by=group_by)

    assert summary["groups"] == [
        {
            "key": key,
            "known_total": "250.00",
            "available_known_total": "250.00",
            "coverage": "complete",
        }
        for key in keys
    ]


def test_a_holding_of_nothing_joins_no_group(brokers: Brokers) -> None:
    brokers.post(
        OPERATIONS,
        {
            "type": "cash_out",
            "account_id": brokers.broker_b,
            "asset_id": brokers.share,
            "quantity": "10",
            "booked_on": DAY,
        },
    )

    summary = brokers.summary(currency="EUR", group_by="currency")

    assert summary["groups"] == [
        {
            "key": "EUR",
            "known_total": "50.00",
            "available_known_total": "50.00",
            "coverage": "complete",
        }
    ]


def test_holdings_are_grouped_by_their_institution(brokers: Brokers) -> None:
    summary = brokers.summary(currency="EUR", group_by="institution")

    assert summary["groups"] == [
        {
            "key": brokers.institution_b,
            "known_total": "50.00",
            "available_known_total": "50.00",
            "coverage": "partial",
        }
    ]


def test_an_unknown_report_currency_is_refused(
    client: TestClient, alice: dict[str, str]
) -> None:
    response = client.get(
        SUMMARY, params={"as_of": AS_OF, "currency": "XYZ"}, headers=alice
    )

    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [
        {"path": "currency", "reason": "unknown_currency"}
    ]


def test_boris_sees_none_of_alices_holdings_or_quotes(
    brokers: Brokers, client: TestClient, identity_provider: IdentityProvider
) -> None:
    brokers.quote(brokers.share, "EUR", "20")
    boris = identity_provider.bearer("boris")

    response = client.get(
        SUMMARY, params={"as_of": AS_OF, "currency": "EUR"}, headers=boris
    )

    assert response.json() == {
        "as_of": AS_OF,
        "currency": "EUR",
        "known_total": "0.00",
        "available_known_total": "0.00",
        "coverage": "complete",
        "unvalued": [],
        "quotes_used": [],
    }

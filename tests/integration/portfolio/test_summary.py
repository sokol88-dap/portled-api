"""The portfolio summary: holdings valued in one currency, with what is missing
(docs/accounting.md#valuation-and-report-currency)."""

from collections import defaultdict
from collections.abc import Awaitable, Callable, Generator, Iterable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, event, insert
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.util import await_

from src.catalog.tables import accounts, assets
from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork
from src.ledger import posting_handler
from src.ledger.core import balances
from src.ledger.core.balances import (
    Anchor,
    DatedQuantity,
    Reconciliation,
    Snapshot,
)
from src.ledger.core.commands import CashIn
from src.ledger.repository import AccountHolder
from src.ledger.tables import balance_snapshots
from src.portfolio import schemas, service

if TYPE_CHECKING:
    from conftest import IdentityProvider, MakeUser

SUMMARY = "/api/v1/portfolio/summary"
QUOTES = "/api/v1/quotes"
INSTITUTIONS = "/api/v1/institutions"
ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
OPERATIONS = "/api/v1/operations"
POSITIONS = "/api/v1/positions"
SNAPSHOTS = "/api/v1/balance-snapshots"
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

    def get(self, path: str, **params: str) -> Any:
        response = self.client.get(path, params=params, headers=self.headers)
        assert response.status_code == 200, response.text
        return response.json()

    def summary(self, **params: str) -> Json:
        found: Json = self.get(SUMMARY, **{"as_of": AS_OF, **params})
        return found

    def fiat(self, code: str) -> str:
        [asset] = self.get(ASSETS, identifier=code)
        id_: str = asset["id"]
        return id_

    def account(
        self, kind: str, label: str, tracking_mode: str = "ledger", **fields: object
    ) -> str:
        return self.post(
            ACCOUNTS,
            {"kind": kind, "label": label, "tracking_mode": tracking_mode, **fields},
        )

    def cash(
        self,
        kind: str,
        account_id: str,
        asset_id: str,
        quantity: str,
        booked_on: str = DAY,
    ) -> str:
        return self.post(
            OPERATIONS,
            {
                "type": kind,
                "account_id": account_id,
                "asset_id": asset_id,
                "quantity": quantity,
                "booked_on": booked_on,
            },
        )

    def snapshot(
        self,
        account_id: str,
        asset_id: str,
        observed_on: str,
        quantity: str,
        purpose: str = "statement",
        **fields: object,
    ) -> str:
        return self.post(
            SNAPSHOTS,
            {
                "account_id": account_id,
                "asset_id": asset_id,
                "observed_on": observed_on,
                "quantity": quantity,
                "purpose": purpose,
                "source": f"Statement of {quantity} on {observed_on}",
                **fields,
            },
        )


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


def holder_id(entry: Json) -> str:
    """The account a holding is at, or the transfer that holds it in transit."""
    holder = entry["holder"]
    id_: str = holder["account_id" if holder["kind"] == "account" else "operation_id"]
    return id_


def entry_of(summary: Json, holder: str, asset_id: str) -> Json:
    [entry] = [
        entry
        for entry in summary["holdings"]
        if (holder_id(entry), entry["asset_id"]) == (holder, asset_id)
    ]
    found: Json = entry
    return found


@pytest.mark.parametrize("asked", [{}, {"holdings": "false"}], ids=["unsaid", "false"])
def test_without_holdings_the_answer_is_what_it_was(
    brokers: Brokers, asked: dict[str, str]
) -> None:
    price = brokers.quote(brokers.share, "EUR", "20")

    summary = brokers.summary(currency="EUR", group_by="country", **asked)

    assert summary == {
        "as_of": AS_OF,
        "currency": "EUR",
        "known_total": "250.00",
        "available_known_total": "250.00",
        "coverage": "complete",
        "unvalued": [],
        "quotes_used": [
            {
                "asset_id": brokers.share,
                "quote_currency": "EUR",
                "price": price["price"],
                "date": DAY,
                "source": "manual",
            }
        ],
        "groups": [
            {
                "key": "CY",
                "known_total": "250.00",
                "available_known_total": "250.00",
                "coverage": "complete",
            }
        ],
    }


@dataclass(frozen=True, slots=True)
class Overview:
    """What A06 holds, in GEL, with 40 GEL blocked and 25 of its 100 USD in transit,
    beside Alice's shares, which nothing prices, and her euros, which no rate
    converts."""

    brokers: Brokers
    bank_a: str
    current: str
    pension: str
    transfer: str
    usd: str
    gel: str
    rub: str


@pytest.fixture
def overview(brokers: Brokers) -> Overview:
    bank_a = brokers.post(
        INSTITUTIONS, {"name": "Bank A", "type": "bank", "country": "GE"}
    )
    current, savings = (
        brokers.account("bank", label, institution_id=bank_a, currencies=["USD", "GEL"])
        for label in ("Current", "Savings")
    )
    pension = brokers.account(
        "pension", "Pension", tracking_mode="snapshot", currencies=["RUB"]
    )
    usd, gel, rub = (brokers.fiat(code) for code in ("USD", "GEL", "RUB"))
    for asset_id, quantity in ((usd, "100"), (gel, "270")):
        brokers.snapshot(current, asset_id, "2026-10-30", quantity, purpose="opening")
    brokers.post(
        OPERATIONS,
        {
            "type": "restrict",
            "account_id": current,
            "asset_id": gel,
            "quantity": "40",
            "on": AS_OF,
            "evidence": "Bank A statement",
        },
    )
    transfer = brokers.post(
        OPERATIONS,
        {
            "type": "transfer",
            "from_account_id": current,
            "to_account_id": savings,
            "asset_id": usd,
            "quantity": "25",
            "sent_on": AS_OF,
        },
    )
    brokers.quote(usd, "GEL", "2.70", quoted_on=AS_OF)
    return Overview(brokers, bank_a, current, pension, transfer, usd, gel, rub)


def test_each_entry_is_its_position_with_five_more_fields(overview: Overview) -> None:
    summary = overview.brokers.summary(currency="GEL", holdings="true")

    positions = overview.brokers.get(POSITIONS, as_of=AS_OF)["positions"]
    added = {"value", "available_value", "reason", "group_key", "statement"}
    assert len(positions) == 6
    assert [
        {name: field for name, field in entry.items() if name not in added}
        for entry in summary["holdings"]
    ] == positions
    assert all(added <= entry.keys() for entry in summary["holdings"])


def test_each_entry_has_its_value_or_the_reason_it_has_none(
    overview: Overview,
) -> None:
    summary = overview.brokers.summary(currency="GEL", holdings="true")

    assert {
        (holder_id(entry), entry["asset_id"]): (
            entry["value"],
            entry["available_value"],
            entry["reason"],
        )
        for entry in summary["holdings"]
    } == {
        (overview.current, overview.usd): ("202.50", "202.50", None),
        (overview.current, overview.gel): ("270.00", "230.00", None),
        (overview.transfer, overview.usd): ("67.50", "0.00", None),
        (overview.pension, overview.rub): (None, None, "unknown_quantity"),
        (overview.brokers.broker_b, overview.brokers.share): (
            None,
            None,
            "missing_price",
        ),
        (overview.brokers.broker_b, overview.brokers.eur): (
            None,
            None,
            "missing_fx_rate",
        ),
    }
    assert summary["known_total"] == "540.00"
    assert summary["available_known_total"] == "432.50"


def test_asking_for_the_holdings_changes_nothing_else(overview: Overview) -> None:
    asked = overview.brokers.summary(
        currency="GEL", group_by="currency", holdings="true"
    )

    del asked["holdings"]

    assert asked == overview.brokers.summary(currency="GEL", group_by="currency")


def test_without_group_by_no_entry_has_a_key(overview: Overview) -> None:
    summary = overview.brokers.summary(currency="GEL", holdings="true")

    assert {entry["group_key"] for entry in summary["holdings"]} == {None}


def added_up(entries: list[Json], field: str) -> Decimal:
    return sum(
        (Decimal(entry[field]) for entry in entries if entry[field] is not None),
        Decimal(0),
    )


@pytest.mark.parametrize("group_by", ["account_kind", "institution", "country"])
def test_the_values_of_each_keys_entries_add_up_to_its_group(
    overview: Overview, group_by: str
) -> None:
    summary = overview.brokers.summary(
        currency="GEL", group_by=group_by, holdings="true"
    )

    assert_groups_add_up(summary)
    key_at_bank_a = {
        "account_kind": "bank",
        "institution": overview.bank_a,
        "country": "GE",
    }[group_by]
    at_bank_a = entry_of(summary, overview.current, overview.usd)
    in_transit = entry_of(summary, overview.transfer, overview.usd)
    assert (at_bank_a["group_key"], in_transit["group_key"]) == (key_at_bank_a, None)


def test_units_in_transit_have_the_key_of_their_currency(overview: Overview) -> None:
    summary = overview.brokers.summary(
        currency="GEL", group_by="currency", holdings="true"
    )

    assert_groups_add_up(summary)
    in_transit = entry_of(summary, overview.transfer, overview.usd)
    unpriced = entry_of(summary, overview.brokers.broker_b, overview.brokers.share)
    assert (in_transit["group_key"], unpriced["group_key"]) == ("USD", None)


def assert_groups_add_up(summary: Json) -> None:
    """Every key an entry has is a group, whose totals its entries' values make."""
    by_key: defaultdict[str | None, list[Json]] = defaultdict(list)
    for entry in summary["holdings"]:
        by_key[entry["group_key"]].append(entry)
    assert {
        group["key"]: (
            Decimal(group["known_total"]),
            Decimal(group["available_known_total"]),
        )
        for group in summary["groups"]
    } == {
        key: (added_up(entries, "value"), added_up(entries, "available_value"))
        for key, entries in by_key.items()
    }


def test_values_rounded_on_their_own_may_not_add_up_to_the_total(
    brokers: Brokers,
) -> None:
    """Three thirds of a dollar make one, which 0.33 three times doesn't."""
    jars = [
        brokers.account("wallet", label, currencies=["GEL", "USD"])
        for label in ("Jar 1", "Jar 2", "Jar 3")
    ]
    gel = brokers.fiat("GEL")
    for jar in jars:
        brokers.cash("cash_in", jar, gel, "1")
    brokers.quote(brokers.fiat("USD"), "GEL", "3")

    summary = brokers.summary(currency="USD", holdings="true")

    values = [
        entry["value"] for entry in summary["holdings"] if entry["asset_id"] == gel
    ]
    assert values == ["0.33", "0.33", "0.33"]
    assert summary["known_total"] == "1.00"


def test_a_holding_of_nothing_is_listed_with_its_key_but_no_group(
    brokers: Brokers,
) -> None:
    brokers.quote(brokers.share, "USD", "20")
    brokers.cash("cash_out", brokers.broker_b, brokers.share, "10")

    summary = brokers.summary(currency="EUR", group_by="currency", holdings="true")

    entry = entry_of(summary, brokers.broker_b, brokers.share)
    assert (entry["value"], entry["available_value"]) == ("0.00", "0.00")
    assert (entry["reason"], entry["group_key"]) == (None, "USD")
    assert [group["key"] for group in summary["groups"]] == ["EUR"]


def test_a_holding_of_nothing_that_no_quote_prices_has_no_currency(
    brokers: Brokers,
) -> None:
    brokers.cash("cash_out", brokers.broker_b, brokers.share, "10")

    summary = brokers.summary(currency="EUR", group_by="currency", holdings="true")

    entry = entry_of(summary, brokers.broker_b, brokers.share)
    assert (entry["value"], entry["group_key"]) == ("0.00", None)
    assert [group["key"] for group in summary["groups"]] == ["EUR"]


@pytest.fixture
def stated(brokers: Brokers) -> str:
    """An account of A05 with statements of its GEL around the anchor it adopted: 100
    came in on 15 September, 20 on 1 October and 7 on 25 October."""
    current = brokers.account(
        "bank", "Current", institution_id=brokers.institution_b, currencies=["GEL"]
    )
    gel = brokers.fiat("GEL")
    brokers.snapshot(current, gel, "2026-09-30", "100", purpose="opening")
    for quantity, booked_on in (
        ("100", "2026-09-15"),
        ("20", "2026-10-01"),
        ("7", "2026-10-25"),
    ):
        brokers.cash("cash_in", current, gel, quantity, booked_on)
    brokers.snapshot(
        current, gel, "2026-08-31", "0", purpose="opening", adopt_as_opening=True
    )
    brokers.snapshot(current, gel, "2026-08-15", "3")
    mistaken = brokers.snapshot(current, gel, "2026-10-05", "125")
    brokers.snapshot(
        current,
        gel,
        "2026-10-05",
        "121",
        document_date="2026-10-06",
        supersedes_id=mistaken,
        reason="Misread",
    )
    brokers.snapshot(current, gel, "2026-10-20", "130")
    brokers.snapshot(current, gel, "2026-10-20", "122")
    brokers.snapshot(current, gel, "2026-11-05", "500")
    return current


@pytest.mark.parametrize(
    ("as_of", "quantity", "calculated", "difference", "history_status"),
    [
        ("2026-08-20", 3, None, None, "before_first_anchor"),
        ("2026-09-10", 3, None, None, "before_first_anchor"),
        ("2026-09-30", 100, 100, 0, "anchored"),
        ("2026-10-10", 121, 120, 1, "anchored"),
        ("2026-10-20", 122, 120, 2, "anchored"),
        ("2026-10-31", 122, 120, 2, "anchored"),
        ("2026-11-05", 500, 127, 373, "anchored"),
    ],
    ids=[
        "history-unknown",
        "statement-before-the-anchor",
        "adopted-opening",
        "corrected",
        "later-of-two-on-the-day",
        "before-a-later-credit",
        "the-last",
    ],
)
def test_an_entry_has_its_latest_statement_as_the_snapshot_list_reconciles_it(
    brokers: Brokers,
    stated: str,
    as_of: str,
    quantity: int,
    calculated: int | None,
    difference: int | None,
    history_status: str,
) -> None:
    gel = brokers.fiat("GEL")

    summary = brokers.summary(as_of=as_of, currency="GEL", holdings="true")

    statement = entry_of(summary, stated, gel)["statement"]
    [listed] = [
        entry
        for entry in brokers.get(SNAPSHOTS, account_id=stated)
        if entry["id"] == statement["id"]
    ]
    assert listed["active"]
    assert statement == {
        name: listed[name]
        for name in ("id", "observed_on", "document_date", "source", "reconciliation")
    }
    reconciliation = statement["reconciliation"]
    assert Decimal(reconciliation["stated"]) == quantity
    assert (
        as_decimal(reconciliation["calculated"]),
        as_decimal(reconciliation["difference"]),
        reconciliation["history_status"],
    ) == (calculated, difference, history_status)


def as_decimal(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


def test_a_statement_that_contradicts_a_holding_of_nothing_is_shown(
    brokers: Brokers,
) -> None:
    brokers.cash("cash_out", brokers.broker_b, brokers.eur, "50")
    brokers.snapshot(brokers.broker_b, brokers.eur, "2026-10-15", "5.00")

    summary = brokers.summary(currency="EUR", holdings="true")

    entry = entry_of(summary, brokers.broker_b, brokers.eur)
    assert entry["value"] == "0.00"
    assert Decimal(entry["statement"]["reconciliation"]["difference"]) == Decimal(
        "5.00"
    )


def test_a_holding_no_statement_checks_has_none(overview: Overview) -> None:
    """The sender's statement isn't the transfer's, and a snapshot-mode balance is
    itself a statement."""
    brokers = overview.brokers
    sent = brokers.snapshot(overview.current, overview.usd, AS_OF, "75")
    observed = brokers.snapshot(overview.pension, overview.rub, AS_OF, "75000")

    summary = brokers.summary(currency="GEL", holdings="true")

    pension = entry_of(summary, overview.pension, overview.rub)
    assert pension["observation"]["id"] == observed
    assert {
        (holder_id(entry), entry["asset_id"]): entry["statement"]["id"]
        for entry in summary["holdings"]
        if entry["statement"] is not None
    } == {(overview.current, overview.usd): sent}


def test_alice_and_boris_are_each_given_only_their_own_holdings(
    overview: Overview, client: TestClient, identity_provider: IdentityProvider
) -> None:
    headers = identity_provider.bearer("boris")
    wallet = created_id(
        client.post(
            ACCOUNTS,
            json={"kind": "wallet", "label": "Wallet", "tracking_mode": "ledger"},
            headers=headers,
        )
    )
    coin = created_id(
        client.post(ASSETS, json={"class": "crypto", "name": "Coin C"}, headers=headers)
    )
    created_id(
        client.post(
            SNAPSHOTS,
            json={
                "account_id": wallet,
                "asset_id": coin,
                "observed_on": DAY,
                "quantity": "1",
                "purpose": "statement",
                "source": "Wallet export",
            },
            headers=headers,
        )
    )

    response = client.get(
        SUMMARY,
        params={"as_of": AS_OF, "currency": "GEL", "holdings": "true"},
        headers=headers,
    )

    assert [
        (holder_id(entry), entry["asset_id"]) for entry in response.json()["holdings"]
    ] == [(wallet, coin)]
    alices = overview.brokers.summary(currency="GEL", holdings="true")["holdings"]
    assert len(alices) == 6
    assert wallet not in {holder_id(entry) for entry in alices}
    assert coin not in {entry["asset_id"] for entry in alices}


STATEMENTS = 20
HELD_ON = date(2026, 10, 1)


async def hold_coins(uow: UnitOfWork, owner: OwnerId, count: int) -> list[UUID]:
    """Ten of each of ``count`` coins in one wallet, each with a statement on every
    one of 20 days."""
    wallet, coins = new_id(), [new_id() for _ in range(count)]
    async with uow.owner_transaction(owner) as session:
        await session.execute(
            insert(accounts).values(
                owner_id=owner,
                id=wallet,
                kind="wallet",
                label="Wallet A",
                tracking_mode="ledger",
            )
        )
        await session.execute(
            insert(assets),
            [
                {
                    "owner_id": owner,
                    "id": coin,
                    "asset_class": "crypto",
                    "name": "Coin C",
                }
                for coin in coins
            ],
        )
        for coin in coins:
            await posting_handler.post_operation(
                session, owner, CashIn(wallet, coin, Decimal(10), HELD_ON)
            )
        await session.execute(
            insert(balance_snapshots),
            [
                {
                    "owner_id": owner,
                    "id": new_id(),
                    "account_id": wallet,
                    "asset_id": coin,
                    "observed_on": HELD_ON + timedelta(days=day),
                    "quantity": Decimal(10),
                    "purpose": "statement",
                    "source": f"Statement {day}",
                }
                for coin in coins
                for day in range(STATEMENTS)
            ],
        )
    return coins


def summary_query(*, holdings: bool) -> schemas.SummaryQuery:
    return schemas.SummaryQuery(
        as_of=date(2026, 10, 31), currency="EUR", holdings=holdings
    )


@pytest.mark.parametrize("count", [1, 50])
async def test_the_holdings_cost_no_more_queries_and_one_reconciliation_each(
    api_engine: AsyncEngine,
    api_uow: UnitOfWork,
    make_user: MakeUser,
    monkeypatch: pytest.MonkeyPatch,
    count: int,
) -> None:
    owner = await make_user("alice")
    await hold_coins(api_uow, owner, count)
    reconcile = balances.reconcile_checkpoints
    reconciled: list[UUID] = []

    def counted(
        checkpoints: Sequence[Snapshot],
        anchor: Anchor | None,
        movements: Iterable[DatedQuantity],
    ) -> dict[UUID, Reconciliation]:
        reconciled.extend(checkpoint.id for checkpoint in checkpoints)
        return reconcile(checkpoints, anchor, movements)

    monkeypatch.setattr(balances, "reconcile_checkpoints", counted)

    async def cost(*, holdings: bool) -> tuple[int, int]:
        """The statements sent to the database, and the checkpoints reconciled."""
        sent: list[object] = []
        reconciled.clear()

        def note(*args: object) -> None:
            sent.append(args[2])

        event.listen(api_engine.sync_engine, "before_cursor_execute", note)
        try:
            await service.summary(api_uow, owner, summary_query(holdings=holdings))
        finally:
            event.remove(api_engine.sync_engine, "before_cursor_execute", note)
        return len(sent), len(reconciled)

    without, with_holdings = await cost(holdings=False), await cost(holdings=True)

    assert without[0] == with_holdings[0] > 0
    assert (without[1], with_holdings[1]) == (0, count)


@contextmanager
def after_the_first_query_of(
    engine: AsyncEngine, table: str, change: Callable[[], Awaitable[object]]
) -> Generator[None]:
    """Run ``change`` in transactions of its own right after the first query that
    reads ``table``."""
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
        if not ran and f"portled.{table}" in statement:
            ran = True
            await_(change())

    event.listen(engine.sync_engine, "after_cursor_execute", run_once)
    try:
        yield
    finally:
        event.remove(engine.sync_engine, "after_cursor_execute", run_once)
    assert ran


@pytest.mark.parametrize("table", ["ref_currencies", "movements"])
async def test_a_quote_and_an_operation_committed_meanwhile_change_nothing(
    api_engine: AsyncEngine, api_uow: UnitOfWork, make_user: MakeUser, table: str
) -> None:
    """The currency is read before the legs, and the legs before the quotes."""
    owner = await make_user("alice")
    [coin] = await hold_coins(api_uow, owner, 1)
    query = summary_query(holdings=True)

    async def quote(price: str) -> None:
        await service.record_quote(
            api_uow,
            owner,
            schemas.QuoteRequest(
                asset_id=coin,
                quote_currency="EUR",
                quoted_on=HELD_ON,
                price=Decimal(price),
                source="manual",
            ),
        )

    await quote("2")
    before = await service.summary(api_uow, owner, query)
    assert before.holdings is not None
    [held] = before.holdings
    assert isinstance(held.position.holder, AccountHolder)
    wallet = held.position.holder.account_id

    async def change() -> None:
        await quote("3")
        async with api_uow.owner_transaction(owner) as session:
            await posting_handler.post_operation(
                session, owner, CashIn(wallet, coin, Decimal(5), HELD_ON)
            )

    with after_the_first_query_of(api_engine, table, change):
        during = await service.summary(api_uow, owner, query)
    after = await service.summary(api_uow, owner, query)

    assert during == before
    assert (before.totals.known_total, after.totals.known_total) == (
        Fraction(20),
        Fraction(45),
    )

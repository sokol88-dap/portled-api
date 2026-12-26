"""Manual operations over HTTP (docs/api.md#ledger-and-portfolio)."""

import base64
import json
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from itertools import chain
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from fastapi.testclient import TestClient

from src.common.ids import new_id
from src.db.uow import UnitOfWork
from src.ledger import schemas, service

if TYPE_CHECKING:
    from conftest import IdentityProvider, MakeLedger

OPERATIONS = "/api/v1/operations"
ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
DAY = "2026-11-02"
NEXT_DAY = "2026-11-03"

type Json = dict[str, Any]


@dataclass(frozen=True, slots=True)
class Book:
    """One owner's accounts and assets, created over HTTP."""

    headers: dict[str, str]
    wallet_a: str
    wallet_b: str
    bank: str
    coin: str
    usd: str
    gel: str


def created_id(response: httpx2.Response) -> str:
    assert response.status_code == 201, response.text
    id_: str = response.json()["id"]
    return id_


def open_book(client: TestClient, headers: dict[str, str]) -> Book:
    def account(label: str, currencies: list[str]) -> str:
        body = {
            "kind": "wallet",
            "label": label,
            "tracking_mode": "ledger",
            "currencies": currencies,
        }
        return created_id(client.post(ACCOUNTS, json=body, headers=headers))

    def fiat(code: str) -> str:
        found = client.get(ASSETS, params={"identifier": code}, headers=headers)
        id_: str = found.json()[0]["id"]
        return id_

    wallet_a, wallet_b = account("Wallet A", []), account("Wallet B", [])
    bank = account("Current", ["GEL", "USD"])
    coin = {"class": "crypto", "name": "Coin C"}
    return Book(
        headers=headers,
        wallet_a=wallet_a,
        wallet_b=wallet_b,
        bank=bank,
        coin=created_id(client.post(ASSETS, json=coin, headers=headers)),
        usd=fiat("USD"),
        gel=fiat("GEL"),
    )


@pytest.fixture
def alice(client: TestClient, identity_provider: IdentityProvider) -> Book:
    return open_book(client, identity_provider.bearer("alice"))


@pytest.fixture
def boris(client: TestClient, identity_provider: IdentityProvider) -> Book:
    return open_book(client, identity_provider.bearer("boris"))


def stored(quantity: str) -> str:
    """A quantity as ``NUMERIC(38,18)`` keeps it."""
    return f"{Decimal(quantity):.18f}"


def leg(
    leg_no: int,
    role: str,
    holder: Json,
    asset_id: str,
    quantity: str,
    effective_on: str = DAY,
    *,
    bucket: str = "available",
    components: tuple[Json, ...] = (),
    lot_status: str | None = None,
) -> Json:
    return {
        "leg_no": leg_no,
        "holder": holder,
        "asset_id": asset_id,
        "bucket": bucket,
        "quantity": stored(quantity),
        "effective_on": effective_on,
        "role": role,
        "components": list(components),
        "lots": [],
        "lot_status": lot_status,
    }


# The coin was funded with cash_in, which opens no lot, so no lot can account for
# the coins a transfer or its fee takes (docs/accounting.md#lots-and-cost-lineage).
UNRESOLVED = "unresolved"


def at(account_id: str) -> Json:
    return {"kind": "account", "account_id": account_id}


def transfer(book: Book, **changes: object) -> Json:
    return {
        "type": "transfer",
        "from_account_id": book.wallet_a,
        "to_account_id": book.wallet_b,
        "asset_id": book.coin,
        "quantity": "0.400",
        "sent_on": DAY,
        "received_on": DAY,
        "fees": [
            {"account_id": book.wallet_a, "asset_id": book.coin, "quantity": "0.005"}
        ],
        **changes,
    }


def cash_in(book: Book, booked_on: str = DAY, **changes: object) -> Json:
    return {
        "type": "cash_in",
        "account_id": book.bank,
        "asset_id": book.usd,
        "quantity": "1000",
        "booked_on": booked_on,
        **changes,
    }


def fund(client: TestClient, book: Book, account_id: str, asset_id: str) -> str:
    """Deposit 1000 units on DAY, so a debit that draws on them leaves no balance
    below zero."""
    body = cash_in(book, account_id=account_id, asset_id=asset_id)
    return created_id(client.post(OPERATIONS, json=body, headers=book.headers))


def charge(kind: str) -> Callable[[Book], tuple[Json, list[Json]]]:
    def case(book: Book) -> tuple[Json, list[Json]]:
        body = {
            "type": kind,
            "account_id": book.bank,
            "asset_id": book.usd,
            "amount": "1.50",
            "booked_on": DAY,
        }
        return body, [leg(1, kind, at(book.bank), book.usd, "-1.50")]

    return case


def income(kind: str) -> Callable[[Book], tuple[Json, list[Json]]]:
    def case(book: Book) -> tuple[Json, list[Json]]:
        body = {
            "type": kind,
            "account_id": book.bank,
            "asset_id": book.gel,
            "net_amount": "20",
            "booked_on": DAY,
        }
        return body, [leg(1, kind, at(book.bank), book.gel, "20")]

    return case


def cash_case(kind: str, sign: str) -> Callable[[Book], tuple[Json, list[Json]]]:
    def case(book: Book) -> tuple[Json, list[Json]]:
        body = {**cash_in(book), "type": kind}
        return body, [leg(1, kind, at(book.bank), book.usd, f"{sign}1000")]

    return case


def transfer_case(book: Book) -> tuple[Json, list[Json]]:
    return transfer(book), [
        leg(
            1,
            "transfer_out",
            at(book.wallet_a),
            book.coin,
            "-0.400",
            lot_status=UNRESOLVED,
        ),
        leg(
            2,
            "transfer_in",
            at(book.wallet_b),
            book.coin,
            "0.400",
            lot_status=UNRESOLVED,
        ),
        leg(3, "fee", at(book.wallet_a), book.coin, "-0.005", lot_status=UNRESOLVED),
    ]


def fx_case(book: Book) -> tuple[Json, list[Json]]:
    body = {
        "type": "fx",
        "debit": {
            "account_id": book.bank,
            "asset_id": book.usd,
            "amount": "1000",
            "booked_on": DAY,
        },
        "credit": {
            "account_id": book.bank,
            "asset_id": book.gel,
            "amount": "2700",
            "booked_on": NEXT_DAY,
        },
    }
    return body, [
        leg(1, "fx_debit", at(book.bank), book.usd, "-1000"),
        leg(2, "fx_credit", at(book.bank), book.gel, "2700", NEXT_DAY),
    ]


def restrict_case(book: Book) -> tuple[Json, list[Json]]:
    body = {
        "type": "restrict",
        "account_id": book.wallet_a,
        "asset_id": book.coin,
        "quantity": "2",
        "on": DAY,
        "evidence": "Wallet A statement: 2 coins pledged",
    }
    return body, [
        leg(1, "restrict", at(book.wallet_a), book.coin, "-2"),
        leg(2, "restrict", at(book.wallet_a), book.coin, "2", bucket="blocked"),
    ]


VARIANTS: dict[str, Callable[[Book], tuple[Json, list[Json]]]] = {
    "cash_in": cash_case("cash_in", ""),
    "cash_out": cash_case("cash_out", "-"),
    "transfer": transfer_case,
    "fx": fx_case,
    "interest": income("interest"),
    "dividend": income("dividend"),
    "fee": charge("fee"),
    "tax_withheld": charge("tax_withheld"),
    "restrict": restrict_case,
}


def as_listed(operation: Json) -> Json:
    """The operation as a posting's reply and the list give it: only
    ``GET /operations/{id}`` adds its revisions, evidence and facts."""
    detail = {"revisions", "evidence", "facts"}
    return {key: value for key, value in operation.items() if key not in detail}


@pytest.mark.parametrize("kind", VARIANTS)
def test_each_operation_type_posts_its_legs_and_reads_back_the_same(
    client: TestClient, alice: Book, kind: str
) -> None:
    body, legs = VARIANTS[kind](alice)
    fund(client, alice, alice.bank, alice.usd)
    fund(client, alice, alice.wallet_a, alice.coin)

    posted = client.post(OPERATIONS, json=body, headers=alice.headers)

    assert posted.status_code == 201, posted.text
    operation = posted.json()
    assert operation == {
        "id": operation["id"],
        "type": kind,
        "status": "active",
        "revision": 1,
        "occurred_on": DAY,
        "movements": legs,
    }
    read = client.get(f"{OPERATIONS}/{operation['id']}", headers=alice.headers)
    assert as_listed(read.json()) == operation


def test_a_transfer_received_later_passes_through_its_transit_holder(
    client: TestClient, alice: Book
) -> None:
    body = transfer(alice, received_on=NEXT_DAY, fees=[])
    fund(client, alice, alice.wallet_a, alice.coin)

    operation = client.post(OPERATIONS, json=body, headers=alice.headers).json()

    transit = {"kind": "transit", "operation_id": operation["id"]}
    assert operation["movements"] == [
        leg(
            1,
            "transfer_out",
            at(alice.wallet_a),
            alice.coin,
            "-0.400",
            lot_status=UNRESOLVED,
        ),
        leg(
            2,
            "transit_in",
            transit,
            alice.coin,
            "0.400",
            bucket="in_transit",
            lot_status=UNRESOLVED,
        ),
        leg(
            3,
            "transit_out",
            transit,
            alice.coin,
            "-0.400",
            NEXT_DAY,
            bucket="in_transit",
            lot_status=UNRESOLVED,
        ),
        leg(
            4,
            "transfer_in",
            at(alice.wallet_b),
            alice.coin,
            "0.400",
            NEXT_DAY,
            lot_status=UNRESOLVED,
        ),
    ]


def test_income_keeps_its_disclosed_components_on_its_leg(
    client: TestClient, alice: Book
) -> None:
    body = {
        "type": "dividend",
        "account_id": alice.bank,
        "asset_id": alice.usd,
        "net_amount": "8.50",
        "booked_on": DAY,
        "components": {
            "gross": {"asset_id": alice.usd, "amount": "10"},
            "withholding": [
                {"asset_id": alice.usd, "amount": "1.50", "account_id": alice.bank}
            ],
        },
    }

    operation = client.post(OPERATIONS, json=body, headers=alice.headers).json()

    assert operation["movements"] == [
        leg(
            1,
            "dividend",
            at(alice.bank),
            alice.usd,
            "8.50",
            components=(
                {
                    "kind": "gross",
                    "asset_id": alice.usd,
                    "amount": stored("10"),
                    "account_id": None,
                },
                {
                    "kind": "withholding",
                    "asset_id": alice.usd,
                    "amount": stored("1.50"),
                    "account_id": alice.bank,
                },
            ),
        )
    ]


def without(body: Json, key: str) -> Json:
    return {name: value for name, value in body.items() if name != key}


def test_a_currency_names_the_owners_fiat_asset(
    client: TestClient, alice: Book
) -> None:
    body = {**without(cash_in(alice), "asset_id"), "currency": "USD"}

    operation = client.post(OPERATIONS, json=body, headers=alice.headers).json()

    assert operation["movements"][0]["asset_id"] == alice.usd


def test_a_currency_the_owner_has_not_used_gets_its_fiat_asset(
    client: TestClient, alice: Book
) -> None:
    body = {**without(cash_in(alice), "asset_id"), "currency": "EUR"}

    operation = client.post(OPERATIONS, json=body, headers=alice.headers).json()

    euro = client.get(ASSETS, params={"identifier": "EUR"}, headers=alice.headers)
    assert [operation["movements"][0]["asset_id"]] == [
        asset["id"] for asset in euro.json()
    ]


@pytest.mark.parametrize(
    ("changes", "fields"),
    [
        ({}, [{"path": "asset_id", "reason": "missing"}]),
        ({"currency": "XXZ"}, [{"path": "currency", "reason": "unknown_currency"}]),
    ],
    ids=["neither", "unknown_currency"],
)
def test_cash_without_a_known_asset_is_refused(
    client: TestClient, alice: Book, changes: Json, fields: list[Json]
) -> None:
    body = {**without(cash_in(alice), "asset_id"), **changes}

    response = client.post(OPERATIONS, json=body, headers=alice.headers)

    assert response.status_code == 422
    assert response.json()["error"]["fields"] == fields


def test_cash_naming_both_an_asset_and_a_currency_is_refused(
    client: TestClient, alice: Book
) -> None:
    response = client.post(
        OPERATIONS, json=cash_in(alice, currency="USD"), headers=alice.headers
    )

    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [
        {"path": "asset_id", "reason": "ambiguous_asset"}
    ]


def usd_fees(book: Book) -> list[Json]:
    fee = {"account_id": book.bank, "currency": "USD", "quantity": "1"}
    return [fee, {**fee, "currency": "GEL"}]


def exchange_by_currency(book: Book) -> Json:
    leg = {"account_id": book.bank, "amount": "1", "booked_on": DAY}
    return {
        "type": "fx",
        "debit": {**leg, "currency": "USD"},
        "credit": {**leg, "currency": "GEL"},
        "fees": usd_fees(book),
    }


def income_by_currency(kind: str) -> Callable[[Book], Json]:
    def body(book: Book) -> Json:
        part = {"currency": "GEL", "amount": "1"}
        return {
            **without(income(kind)(book)[0], "asset_id"),
            "currency": "GEL",
            "components": {
                "gross": part,
                "withholding": [part, part],
                "fees": [part],
            },
        }

    return body


def charge_by_currency(kind: str) -> Callable[[Book], Json]:
    def body(book: Book) -> Json:
        return {**without(charge(kind)(book)[0], "asset_id"), "currency": "USD"}

    return body


def cash_by_currency(kind: str) -> Callable[[Book], Json]:
    def body(book: Book) -> Json:
        return {
            **without(cash_in(book), "asset_id"),
            "type": kind,
            "currency": "USD",
        }

    return body


def trade_by_currency(kind: str) -> Callable[[Book], Json]:
    def body(book: Book) -> Json:
        terms = (
            {"trade_amount": "1", "trade_currency": "USD"}
            if kind == "buy"
            else {"proceeds": "1", "currency": "USD"}
        )
        return {
            "type": kind,
            "custody_account_id": book.wallet_a,
            "asset_id": book.coin,
            "units": "1",
            "cash_account_id": book.bank,
            "trade_on": DAY,
            "fees": usd_fees(book),
            **terms,
        }

    return body


BY_CURRENCY: dict[str, Callable[[Book], Json]] = {
    "cash_in": cash_by_currency("cash_in"),
    "cash_out": cash_by_currency("cash_out"),
    "transfer": lambda book: transfer(book, fees=usd_fees(book)),
    "fx": exchange_by_currency,
    "buy": trade_by_currency("buy"),
    "sell": trade_by_currency("sell"),
    "interest": income_by_currency("interest"),
    "dividend": income_by_currency("dividend"),
    "fee": charge_by_currency("fee"),
    "tax_withheld": charge_by_currency("tax_withheld"),
}
INCOME_PLACES = [
    "",
    "components.gross.",
    "components.withholding.0.",
    "components.withholding.1.",
    "components.fees.0.",
]
# Each place of a body that names an asset or a currency, exactly one of the two.
PLACES = [
    (kind, place)
    for kind, places in {
        "cash_in": [""],
        "cash_out": [""],
        "transfer": ["fees.0.", "fees.1."],
        "fx": ["debit.", "credit.", "fees.0.", "fees.1."],
        "buy": ["fees.0.", "fees.1."],
        "sell": ["fees.0.", "fees.1."],
        "interest": INCOME_PLACES,
        "dividend": INCOME_PLACES,
        "fee": [""],
        "tax_withheld": [""],
    }.items()
    for place in places
]


def naming(body: Json, **parts: tuple[str, Json]) -> Json:
    """The body with what each of ``parts`` names, at its place, instead of its
    ``currency``."""
    # Parts written once and used twice become parts of their own.
    changed: Json = json.loads(json.dumps(body))
    for place, names in parts.values():
        part: Any = changed
        for step in place.split(".")[:-1]:
            part = part[int(step) if step.isdigit() else step]
        del part["currency"]
        part.update(names)
    return changed


def refused_fields(response: httpx2.Response) -> list[Json]:
    assert response.status_code == 422, response.text
    fields: list[Json] = response.json()["error"]["fields"]
    return fields


@pytest.mark.parametrize(("kind", "place"), PLACES)
def test_each_place_takes_exactly_one_known_asset_or_currency(
    client: TestClient, alice: Book, kind: str, place: str
) -> None:
    body = BY_CURRENCY[kind](alice)

    def refused(**names: str) -> list[Json]:
        sent = naming(body, part=(place, names))
        response = client.post(OPERATIONS, json=sent, headers=alice.headers)
        return refused_fields(response)

    assert refused() == [{"path": f"{place}asset_id", "reason": "missing"}]
    assert refused(asset_id=alice.usd, currency="USD") == [
        {"path": f"{place}asset_id", "reason": "ambiguous_asset"}
    ]
    assert refused(currency="XXZ") == [
        {"path": f"{place}currency", "reason": "unknown_currency"}
    ]


def income_with_four_faults(book: Book) -> tuple[Json, list[Json]]:
    body = naming(
        BY_CURRENCY["interest"](book),
        itself=("", {"currency": "XXZ"}),
        gross=("components.gross.", {}),
        second=(
            "components.withholding.1.",
            {"asset_id": book.gel, "currency": "GEL"},
        ),
        fee=("components.fees.0.", {"currency": "ZZZ"}),
    )
    return body, [
        {"path": "currency", "reason": "unknown_currency"},
        {"path": "components.gross.asset_id", "reason": "missing"},
        {"path": "components.withholding.1.asset_id", "reason": "ambiguous_asset"},
        {"path": "components.fees.0.currency", "reason": "unknown_currency"},
    ]


def exchange_with_three_faults(book: Book) -> tuple[Json, list[Json]]:
    body = naming(
        BY_CURRENCY["fx"](book),
        debit=("debit.", {"currency": "XXZ"}),
        credit=("credit.", {"asset_id": book.gel, "currency": "GEL"}),
        fee=("fees.1.", {}),
    )
    return body, [
        {"path": "debit.currency", "reason": "unknown_currency"},
        {"path": "credit.asset_id", "reason": "ambiguous_asset"},
        {"path": "fees.1.asset_id", "reason": "missing"},
    ]


def trade_with_three_faults(
    kind: str, currency: str
) -> Callable[[Book], tuple[Json, list[Json]]]:
    def case(book: Book) -> tuple[Json, list[Json]]:
        body = naming(
            {**BY_CURRENCY[kind](book), currency: "XXZ"},
            first=("fees.0.", {}),
            second=("fees.1.", {"currency": "ZZZ"}),
        )
        return body, [
            {"path": currency, "reason": "unknown_currency"},
            {"path": "fees.0.asset_id", "reason": "missing"},
            {"path": "fees.1.currency", "reason": "unknown_currency"},
        ]

    return case


SEVERAL_FAULTS: dict[str, Callable[[Book], tuple[Json, list[Json]]]] = {
    "interest": income_with_four_faults,
    "fx": exchange_with_three_faults,
    "buy": trade_with_three_faults("buy", "trade_currency"),
    "sell": trade_with_three_faults("sell", "currency"),
}


@pytest.mark.parametrize("kind", SEVERAL_FAULTS)
def test_every_part_at_fault_is_named_in_one_answer(
    client: TestClient, alice: Book, kind: str
) -> None:
    body, fields = SEVERAL_FAULTS[kind](alice)

    response = client.post(OPERATIONS, json=body, headers=alice.headers)

    assert refused_fields(response) == fields


@pytest.mark.parametrize("kind", SEVERAL_FAULTS)
def test_a_correction_names_the_parts_at_fault_as_the_operation_does(
    client: TestClient, alice: Book, kind: str
) -> None:
    posted = post(client, alice, cash_in(alice))
    body, fields = SEVERAL_FAULTS[kind](alice)

    response = client.post(
        f"{OPERATIONS}/{posted}/corrections",
        json={"expected_revision": 1, "reason": "Wrong type", "replace": body},
        headers=alice.headers,
    )

    assert refused_fields(response) == fields


REFUSED_FIELDS: dict[str, tuple[Callable[[Book], Json], list[Json]]] = {
    "pydantic": (
        lambda book: transfer(
            book,
            fees=[
                {"account_id": book.wallet_a, "asset_id": book.coin, "quantity": 0.5}
            ],
        ),
        [{"path": "fees.0.quantity", "reason": "invalid_decimal"}],
    ),
    "core": (
        lambda book: transfer(book, received_on="2026-11-01"),
        [{"path": "received_on", "reason": "received_before_sent"}],
    ),
    "unknown_type": (
        lambda book: transfer(book, type="barter"),
        [{"path": "type", "reason": "invalid_variant"}],
    ),
    "no_type": (
        lambda book: without(transfer(book), "type"),
        [{"path": "type", "reason": "missing"}],
    ),
    "owner_id": (
        lambda book: transfer(book, owner_id=book.wallet_a),
        [{"path": "owner_id", "reason": "owner_override_forbidden"}],
    ),
}


@pytest.mark.parametrize("refusal", REFUSED_FIELDS)
def test_a_refused_field_is_named_relative_to_the_operation(
    client: TestClient, alice: Book, refusal: str
) -> None:
    body, fields = REFUSED_FIELDS[refusal]

    response = client.post(OPERATIONS, json=body(alice), headers=alice.headers)

    assert response.status_code == 422
    assert response.json()["error"]["fields"] == fields


FOREIGN_REFERENCES: dict[str, Callable[[Book, Book], Json]] = {
    "account": lambda alice, boris: cash_in(alice, account_id=boris.bank),
    "asset": lambda alice, boris: cash_in(alice, asset_id=boris.usd),
    "receiver": lambda alice, boris: transfer(alice, to_account_id=boris.wallet_b),
    "fee_account": lambda alice, boris: transfer(
        alice,
        fees=[{"account_id": boris.wallet_a, "asset_id": alice.coin, "quantity": "1"}],
    ),
    "fx_credit_asset": lambda alice, boris: {
        **fx_case(alice)[0],
        "credit": {**fx_case(alice)[0]["credit"], "asset_id": boris.gel},
    },
    "component_asset": lambda alice, boris: {
        **income("interest")(alice)[0],
        "components": {"withholding": [{"asset_id": boris.gel, "amount": "1"}]},
    },
    "restricted_account": lambda alice, boris: {
        **restrict_case(alice)[0],
        "account_id": boris.wallet_a,
    },
}


@pytest.mark.parametrize("reference", FOREIGN_REFERENCES)
def test_a_command_naming_another_owners_record_gets_404_and_posts_nothing(
    client: TestClient, alice: Book, boris: Book, reference: str
) -> None:
    body = FOREIGN_REFERENCES[reference](alice, boris)

    response = client.post(OPERATIONS, json=body, headers=alice.headers)

    assert response.status_code == 404
    assert response.json()["error"]["reason"] == "not_found"
    for owner in (alice, boris):
        listed = client.get(OPERATIONS, headers=owner.headers).json()
        assert listed == {"items": [], "next_cursor": None}


def test_another_owners_operation_gets_404(
    client: TestClient, alice: Book, boris: Book
) -> None:
    posted = created_id(
        client.post(OPERATIONS, json=cash_in(alice), headers=alice.headers)
    )

    for id_ in (posted, str(new_id())):
        response = client.get(f"{OPERATIONS}/{id_}", headers=boris.headers)
        assert response.status_code == 404


def post(client: TestClient, book: Book, body: Json) -> str:
    return created_id(client.post(OPERATIONS, json=body, headers=book.headers))


def listed(client: TestClient, book: Book, **filters: str) -> list[str]:
    response = client.get(OPERATIONS, params=filters, headers=book.headers)
    assert response.status_code == 200, response.text
    return [operation["id"] for operation in response.json()["items"]]


def test_the_list_is_chronological_with_the_id_breaking_ties(
    client: TestClient, alice: Book
) -> None:
    later = post(client, alice, cash_in(alice, NEXT_DAY))
    first = post(client, alice, cash_in(alice))
    second = post(client, alice, cash_in(alice))

    assert listed(client, alice) == [first, second, later]


def test_the_list_items_are_the_operations_as_read_one_by_one(
    client: TestClient, alice: Book
) -> None:
    funded = fund(client, alice, alice.wallet_a, alice.coin)
    sent = post(client, alice, transfer(alice))

    items = client.get(OPERATIONS, headers=alice.headers).json()["items"]

    assert items == [
        as_listed(client.get(f"{OPERATIONS}/{id_}", headers=alice.headers).json())
        for id_ in (funded, sent)
    ]


def test_pages_follow_the_cursor_to_the_end(client: TestClient, alice: Book) -> None:
    posted = [post(client, alice, cash_in(alice)) for _ in range(3)]

    first = client.get(OPERATIONS, params={"limit": 2}, headers=alice.headers).json()
    rest = client.get(
        OPERATIONS,
        params={"limit": 2, "cursor": first["next_cursor"]},
        headers=alice.headers,
    ).json()

    assert [item["id"] for item in first["items"]] == posted[:2]
    assert [item["id"] for item in rest["items"]] == posted[2:]
    assert rest["next_cursor"] is None


def pages(client: TestClient, book: Book, **query: str) -> list[list[str]]:
    """The IDs on each page of two, from the first page to the last."""
    found: list[list[str]] = []
    cursor: dict[str, str] = {}
    while True:
        response = client.get(
            OPERATIONS,
            params={"limit": "2", **query, **cursor},
            headers=book.headers,
        )
        assert response.status_code == 200, response.text
        page = response.json()
        found.append([operation["id"] for operation in page["items"]])
        if page["next_cursor"] is None:
            return found
        cursor = {"cursor": page["next_cursor"]}


def test_newest_first_is_the_exact_reverse_of_the_list(
    client: TestClient, alice: Book
) -> None:
    """The first page ends in the middle of a day, and so does the second."""
    [last, *shared, first] = [
        post(client, alice, cash_in(alice, booked_on))
        for booked_on in (NEXT_DAY, DAY, DAY, DAY, "2026-11-01")
    ]
    whole = [first, *shared, last]

    assert listed(client, alice) == whole
    assert pages(client, alice) == [whole[:2], whole[2:4], whole[4:]]
    assert pages(client, alice, order="desc") == [
        [last, shared[2]],
        [shared[1], shared[0]],
        [first],
    ]


def test_without_an_order_the_list_and_its_cursor_are_the_ascending_ones(
    client: TestClient, alice: Book
) -> None:
    posted = [post(client, alice, cash_in(alice)) for _ in range(3)]

    unordered, ascending = (
        client.get(OPERATIONS, params={"limit": 2, **order}, headers=alice.headers)
        for order in ({}, {"order": "asc"})
    )

    assert unordered.json() == ascending.json()
    key = f'["{DAY}","{posted[1]}"]'.encode()
    assert (
        unordered.json()["next_cursor"]
        == base64.urlsafe_b64encode(key).rstrip(b"=").decode()
    )


@pytest.mark.parametrize(
    ("issued", "sent"), [("asc", "desc"), ("desc", "asc"), ("desc", None)]
)
def test_a_cursor_of_the_other_order_is_refused(
    client: TestClient, alice: Book, issued: str, sent: str | None
) -> None:
    for _ in range(2):
        post(client, alice, cash_in(alice))
    first = client.get(
        OPERATIONS, params={"limit": 1, "order": issued}, headers=alice.headers
    ).json()

    response = client.get(
        OPERATIONS,
        params={"cursor": first["next_cursor"]}
        | ({} if sent is None else {"order": sent}),
        headers=alice.headers,
    )

    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [
        {"path": "cursor", "reason": "invalid_cursor"}
    ]


@pytest.mark.parametrize("order", ["", "DESC", "newest"])
def test_any_other_order_is_refused(
    client: TestClient, alice: Book, order: str
) -> None:
    response = client.get(OPERATIONS, params={"order": order}, headers=alice.headers)

    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [
        {"path": "order", "reason": "literal_error"}
    ]


def test_an_operation_added_meanwhile_moves_no_other_between_the_newest_pages(
    client: TestClient, alice: Book
) -> None:
    posted = [post(client, alice, cash_in(alice)) for _ in range(4)]
    newest = {"limit": "2", "order": "desc"}
    first = client.get(OPERATIONS, params=newest, headers=alice.headers).json()

    for booked_on in (DAY, NEXT_DAY):
        post(client, alice, cash_in(alice, booked_on))
    rest = client.get(
        OPERATIONS,
        params={**newest, "cursor": first["next_cursor"]},
        headers=alice.headers,
    ).json()

    assert [item["id"] for item in first["items"] + rest["items"]] == posted[::-1]
    assert rest["next_cursor"] is None


def test_a_cursor_the_api_did_not_write_is_refused(
    client: TestClient, alice: Book
) -> None:
    response = client.get(OPERATIONS, params={"cursor": "x!"}, headers=alice.headers)

    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [
        {"path": "cursor", "reason": "invalid_cursor"}
    ]


def test_an_account_lists_the_transfers_it_sent_and_received(
    client: TestClient, alice: Book
) -> None:
    funded = fund(client, alice, alice.wallet_a, alice.coin)
    sent = post(client, alice, transfer(alice))
    deposited = post(client, alice, cash_in(alice))

    assert listed(client, alice, account_id=alice.wallet_a) == [funded, sent]
    assert listed(client, alice, account_id=alice.wallet_b) == [sent]
    assert listed(client, alice, account_id=alice.bank) == [deposited]


def test_the_list_filters_by_asset_type_and_date(
    client: TestClient, alice: Book
) -> None:
    funded = fund(client, alice, alice.wallet_a, alice.coin)
    sent = post(client, alice, transfer(alice))
    deposited = post(client, alice, cash_in(alice, NEXT_DAY))

    assert listed(client, alice, asset_id=alice.coin) == [funded, sent]
    assert listed(client, alice, asset_id=alice.usd) == [deposited]
    assert listed(client, alice, type="cash_in") == [funded, deposited]
    assert listed(client, alice, from_date=NEXT_DAY) == [deposited]
    assert listed(client, alice, to_date=DAY) == [funded, sent]
    assert listed(client, alice, from_date=DAY, to_date=NEXT_DAY) == [
        funded,
        sent,
        deposited,
    ]


def test_the_filters_work_newest_first_too(client: TestClient, alice: Book) -> None:
    funded = fund(client, alice, alice.wallet_a, alice.coin)
    sent = post(client, alice, transfer(alice))
    deposited = post(client, alice, cash_in(alice, NEXT_DAY))

    for filters, matching in (
        ({"account_id": alice.wallet_a}, [sent, funded]),
        ({"asset_id": alice.coin}, [sent, funded]),
        ({"type": "cash_in"}, [deposited, funded]),
        ({"from_date": NEXT_DAY}, [deposited]),
        ({"to_date": DAY}, [sent, funded]),
    ):
        found = pages(client, alice, order="desc", limit="1", **filters)
        assert found == [[operation] for operation in matching]


def test_an_account_and_an_asset_match_only_on_the_same_leg(
    client: TestClient, alice: Book
) -> None:
    """The fee is paid at Wallet A in USD, so Wallet B holds no USD leg."""
    fee = {"account_id": alice.wallet_a, "asset_id": alice.usd, "quantity": "1"}
    fund(client, alice, alice.wallet_a, alice.coin)
    funded = fund(client, alice, alice.wallet_a, alice.usd)
    sent = post(client, alice, transfer(alice, fees=[fee]))

    assert listed(client, alice, account_id=alice.wallet_a, asset_id=alice.usd) == [
        funded,
        sent,
    ]
    assert listed(client, alice, account_id=alice.wallet_b, asset_id=alice.usd) == []


def opened_wallet(client: TestClient, book: Book, opened_on: str) -> str:
    body = {
        "kind": "wallet",
        "label": "New wallet",
        "tracking_mode": "ledger",
        "opened_on": opened_on,
    }
    return created_id(client.post(ACCOUNTS, json=body, headers=book.headers))


def closed_wallet(client: TestClient, book: Book, closed_on: str) -> str:
    body = {"kind": "wallet", "label": "Old wallet", "tracking_mode": "ledger"}
    wallet = created_id(client.post(ACCOUNTS, json=body, headers=book.headers))
    closed = client.patch(
        f"{ACCOUNTS}/{wallet}", json={"closed_on": closed_on}, headers=book.headers
    )
    assert closed.status_code == 200, closed.text
    return wallet


# A command with a leg on DAY at the account given, and the field that dates it.
LEG_AT: dict[str, tuple[Callable[[Book, str], Json], str]] = {
    "cash_in": (lambda book, account: cash_in(book, account_id=account), "booked_on"),
    "sender": (
        lambda book, account: transfer(book, from_account_id=account, fees=[]),
        "sent_on",
    ),
    "receiver": (
        lambda book, account: transfer(book, to_account_id=account, fees=[]),
        "received_on",
    ),
    "fee_account": (
        lambda book, account: transfer(
            book,
            fees=[
                {
                    "account_id": account,
                    "asset_id": book.coin,
                    "quantity": "0.005",
                    "booked_on": DAY,
                }
            ],
        ),
        "fees.0.booked_on",
    ),
    "fx_credit": (
        lambda book, account: {
            **fx_case(book)[0],
            "credit": {**fx_case(book)[0]["credit"], "account_id": account},
        },
        "credit.booked_on",
    ),
}


@pytest.mark.parametrize("leg", LEG_AT)
def test_a_leg_dated_before_its_account_opens_is_refused_and_posts_nothing(
    client: TestClient, alice: Book, leg: str
) -> None:
    """A leg before the opening day would fall before the implicit zero anchor,
    which no balance counts past (docs/accounting.md#ledger-mode)."""
    late = opened_wallet(client, alice, "2026-11-04")
    body, field = LEG_AT[leg]

    response = client.post(OPERATIONS, json=body(alice, late), headers=alice.headers)

    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [
        {"path": field, "reason": "account_not_opened"}
    ]
    assert listed(client, alice) == []


@pytest.mark.parametrize("leg", LEG_AT)
def test_a_leg_dated_after_its_account_closes_is_refused_and_posts_nothing(
    client: TestClient, alice: Book, leg: str
) -> None:
    closed = closed_wallet(client, alice, "2026-11-01")
    body, field = LEG_AT[leg]

    response = client.post(OPERATIONS, json=body(alice, closed), headers=alice.headers)

    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [
        {"path": field, "reason": "account_closed"}
    ]
    assert listed(client, alice) == []


@pytest.mark.parametrize("booked_on", ["2026-10-15", DAY], ids=["before", "the-day"])
def test_a_leg_up_to_its_accounts_closing_day_is_posted(
    client: TestClient, alice: Book, booked_on: str
) -> None:
    """A closed account's history can still be added (spec §1)."""
    closed = closed_wallet(client, alice, DAY)

    response = client.post(
        OPERATIONS,
        json=cash_in(alice, booked_on, account_id=closed),
        headers=alice.headers,
    )

    assert response.status_code == 201, response.text


def test_a_leg_on_its_accounts_opening_day_is_posted(
    client: TestClient, alice: Book
) -> None:
    opened = opened_wallet(client, alice, DAY)

    response = client.post(
        OPERATIONS, json=cash_in(alice, account_id=opened), headers=alice.headers
    )

    assert response.status_code == 201, response.text


def test_another_owners_operations_are_never_listed(
    client: TestClient, alice: Book, boris: Book
) -> None:
    own = post(client, alice, cash_in(alice))
    post(client, boris, cash_in(boris))

    assert listed(client, alice) == [own]
    assert listed(client, alice, account_id=boris.bank) == []


def correct(
    client: TestClient, book: Book, operation_id: str, revision: int, **changes: object
) -> None:
    """Replace or void the operation, whose current revision is ``revision``."""
    response = client.post(
        f"{OPERATIONS}/{operation_id}/corrections",
        json={"expected_revision": revision, "reason": "Mistyped", **changes},
        headers=book.headers,
    )
    assert response.status_code == 201, response.text


def test_a_voided_transfer_is_listed_in_its_old_place_when_asked(
    client: TestClient, alice: Book
) -> None:
    funded = fund(client, alice, alice.wallet_a, alice.coin)
    held = fund(client, alice, alice.wallet_b, alice.coin)
    sent = post(client, alice, transfer(alice))
    later_a, later_b = (
        post(
            client,
            alice,
            cash_in(alice, NEXT_DAY, account_id=wallet, asset_id=alice.coin),
        )
        for wallet in (alice.wallet_a, alice.wallet_b)
    )
    deposited = post(client, alice, cash_in(alice))
    correct(client, alice, sent, 1, void=True)

    for filters, matching in (
        ({"account_id": alice.wallet_a}, [funded, sent, later_a]),
        ({"account_id": alice.wallet_b}, [held, sent, later_b]),
        ({"asset_id": alice.coin}, [funded, held, sent, later_a, later_b]),
        ({"account_id": alice.bank}, [deposited]),
    ):
        asked = {**filters, "include_voided": "true"}
        assert list(chain(*pages(client, alice, **asked))) == matching
        newest = pages(client, alice, order="desc", limit="1", **asked)
        assert newest == [[operation] for operation in matching[::-1]]
        left = [operation for operation in matching if operation != sent]
        assert listed(client, alice, **filters) == left
        assert listed(client, alice, **filters, include_voided="false") == left


def test_a_voided_operation_is_shown_without_what_it_stated(
    client: TestClient, alice: Book
) -> None:
    voided = post(client, alice, cash_in(alice))
    correct(client, alice, voided, 1, void=True)

    found = client.get(
        OPERATIONS,
        params={"account_id": alice.bank, "include_voided": "true"},
        headers=alice.headers,
    )

    assert found.json()["items"] == [
        {
            "id": voided,
            "type": "cash_in",
            "status": "voided",
            "revision": 2,
            "occurred_on": DAY,
            "movements": [],
        }
    ]


def test_an_operation_is_listed_only_where_it_stood_last(
    client: TestClient, alice: Book
) -> None:
    """Both moved from Wallet A to Wallet B. One of them was voided, twice."""
    moved, voided = (
        post(client, alice, cash_in(alice, account_id=alice.wallet_a)) for _ in range(2)
    )
    replacement = cash_in(alice, account_id=alice.wallet_b)
    for operation in (moved, voided):
        correct(client, alice, operation, 1, replace=replacement)
    correct(client, alice, voided, 2, void=True)
    correct(client, alice, voided, 3, void=True)

    def at_wallet(account_id: str) -> list[str]:
        return listed(client, alice, account_id=account_id, include_voided="true")

    assert at_wallet(alice.wallet_a) == []
    assert at_wallet(alice.wallet_b) == [moved, voided]


def test_a_voided_operation_replaced_since_is_matched_by_its_current_legs_alone(
    client: TestClient, alice: Book
) -> None:
    revived = post(client, alice, cash_in(alice, account_id=alice.wallet_a))
    correct(client, alice, revived, 1, void=True)
    replacement = cash_in(alice, account_id=alice.wallet_b)
    correct(client, alice, revived, 2, replace=replacement)

    for wallet, matching in ((alice.wallet_a, []), (alice.wallet_b, [revived])):
        found = listed(client, alice, account_id=wallet, include_voided="true")
        assert found == matching


def test_a_voided_operation_matches_an_account_and_an_asset_only_on_the_same_leg(
    client: TestClient, alice: Book
) -> None:
    """The fee was paid at Wallet A in USD, so Wallet B held no USD leg."""
    fund(client, alice, alice.wallet_a, alice.coin)
    fund(client, alice, alice.wallet_a, alice.usd)
    fee = {"account_id": alice.wallet_a, "asset_id": alice.usd, "quantity": "1"}
    sent = post(client, alice, transfer(alice, fees=[fee]))
    correct(client, alice, sent, 1, void=True)

    def met(account_id: str, asset_id: str) -> bool:
        return sent in listed(
            client,
            alice,
            account_id=account_id,
            asset_id=asset_id,
            include_voided="true",
        )

    assert met(alice.wallet_a, alice.usd)
    assert met(alice.wallet_b, alice.coin)
    assert not met(alice.wallet_b, alice.usd)


def test_a_voided_operation_matches_a_lot_on_a_leg_that_carried_it(
    client: TestClient, alice: Book
) -> None:
    fund(client, alice, alice.bank, alice.usd)
    buy = {
        "type": "buy",
        "custody_account_id": alice.wallet_a,
        "asset_id": alice.coin,
        "units": "10",
        "cash_account_id": alice.bank,
        "trade_amount": "100",
        "trade_currency": "USD",
        "trade_on": DAY,
    }
    bought = post(client, alice, buy)
    [lot] = client.get(
        "/api/v1/lots",
        params={"as_of": DAY, "asset_id": alice.coin},
        headers=alice.headers,
    ).json()["items"]
    sent = post(client, alice, transfer(alice))
    correct(client, alice, sent, 1, void=True)

    def moving_the_lot(**filters: str) -> list[str]:
        return listed(client, alice, lot_id=lot["lot"]["id"], **filters)

    assert moving_the_lot() == [bought]
    assert moving_the_lot(include_voided="true") == [bought, sent]
    received = {"account_id": alice.wallet_b, "include_voided": "true"}
    assert moving_the_lot(**received) == [sent]
    # The bank's leg of the buy carried no lot.
    paid = {"account_id": alice.bank, "include_voided": "true"}
    assert moving_the_lot(**paid) == []


def test_without_an_account_an_asset_or_a_lot_voided_operations_are_always_listed(
    client: TestClient, alice: Book
) -> None:
    voided = post(client, alice, cash_in(alice))
    kept = post(client, alice, cash_in(alice))
    correct(client, alice, voided, 1, void=True)

    for filters in ({}, {"type": "cash_in"}, {"from_date": DAY, "to_date": DAY}):
        assert listed(client, alice, **filters) == [voided, kept]
        assert listed(client, alice, **filters, include_voided="true") == [voided, kept]


def test_another_owners_voided_operations_are_never_listed(
    client: TestClient, alice: Book, boris: Book
) -> None:
    voided = post(client, boris, cash_in(boris))
    correct(client, boris, voided, 1, void=True)

    asked = {"account_id": boris.bank, "include_voided": "true"}
    assert listed(client, boris, **asked) == [voided]
    assert listed(client, alice, **asked) == []
    assert listed(client, alice, include_voided="true") == []


async def test_a_lot_lists_the_operations_that_move_it(
    api_uow: UnitOfWork, make_ledger: MakeLedger
) -> None:
    """``make_ledger`` writes the lot and its allocations, which 2.4 can't post."""
    ledger = await make_ledger("alice")

    found = await service.list_operations(
        api_uow, ledger.owner, schemas.OperationFilters(lot_id=ledger.lot), None
    )

    assert [operation.id for operation in found] == [ledger.transfer]

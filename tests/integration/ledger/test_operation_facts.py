"""An operation's ``facts`` are what a correction's ``replace`` takes, and sent back
unchanged they state the same operation (ADR-0029, docs/accounting.md#corrections)."""

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import date
from typing import TYPE_CHECKING, Any, cast, get_args
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from pydantic import BaseModel
from sqlalchemy import insert, select, update

from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork
from src.ledger import schemas
from src.ledger.tables import (
    idempotency_keys,
    operation_links,
    operation_revisions,
    operations,
)
from support.controlled_extractor import ControlledExtractor
from support.drafts import committed, import_items, items_of, review
from support.public_contract import CONTRACT_FILE

if TYPE_CHECKING:
    from conftest import IdentityProvider

INSTITUTIONS = "/api/v1/institutions"
ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
OPERATIONS = "/api/v1/operations"
POSITIONS = "/api/v1/positions"
LOTS = "/api/v1/lots"
ME = "/api/v1/auth/me"
# Canonical and made up, with a valid check digit.
ISIN = "XS0000000017"
OPENED_ON = "2026-11-01"
BOUGHT_ON = "2026-11-02"
DAY = "2026-11-10"
NEXT_DAY = "2026-11-11"
LATER = "2026-11-12"
AT_THE_END = "2026-11-30"
REASON = "Sent back as it was read"

type Json = dict[str, Any]


def created(response: httpx2.Response) -> Json:
    assert response.status_code == 201, response.text
    body: Json = response.json()
    return body


def refused(response: httpx2.Response, status: int, reason: str) -> Json:
    assert response.status_code == status, response.text
    error: Json = response.json()["error"]
    assert error["reason"] == reason
    return error


def lot_of(operation: Json) -> str:
    """The lot of the operation's first leg: of a buy, the one it opened."""
    lot: str = operation["movements"][0]["lots"][0]["lot_id"]
    return lot


@dataclass(frozen=True, slots=True)
class Books:
    """One owner's accounts, each of which may be overdrawn: ``bank`` holds lari,
    ``broker`` two lots of 10 shares, and ``custody`` one more."""

    client: TestClient
    extractor: ControlledExtractor
    headers: dict[str, str]
    bank: str
    broker: str
    custody: str
    share: str
    lots: tuple[str, ...] = ()

    def post(self, body: Json) -> httpx2.Response:
        return self.client.post(OPERATIONS, json=body, headers=self.headers)

    def posted(self, body: Json) -> str:
        id_: str = created(self.post(body))["id"]
        return id_

    def correct(
        self, operation_id: str, revision: int, key: str | None = None, **change: object
    ) -> httpx2.Response:
        return self.client.post(
            f"{OPERATIONS}/{operation_id}/corrections",
            json={"expected_revision": revision, "reason": REASON, **change},
            headers=self.headers | ({} if key is None else {"Idempotency-Key": key}),
        )

    def got(self, path: str, **query: str) -> Json:
        response = self.client.get(path, params=query, headers=self.headers)
        assert response.status_code == 200, response.text
        body: Json = response.json()
        return body

    def operation(self, operation_id: str) -> Json:
        return self.got(f"{OPERATIONS}/{operation_id}")

    def holdings(self) -> Json:
        """Every position, and every portion of a lot of the share."""
        return {
            "positions": self.got(POSITIONS, as_of=AT_THE_END),
            "lots": self.got(LOTS, as_of=AT_THE_END, asset_id=self.share),
        }

    def fiat(self, currency: str) -> str:
        """The ID of the asset of a currency the owner has used."""
        found = self.client.get(
            ASSETS, params={"identifier": currency}, headers=self.headers
        )
        [asset] = found.json()
        id_: str = asset["id"]
        return id_

    def buy(self, account: str, units: str = "10", **changes: object) -> Json:
        return {
            "type": "buy",
            "custody_account_id": account,
            "asset_id": self.share,
            "units": units,
            "cash_account_id": self.bank,
            "trade_amount": "1000",
            "trade_currency": "GEL",
            "trade_on": BOUGHT_ON,
            **changes,
        }

    def sell(self, account: str, units: str = "3", **changes: object) -> Json:
        return {
            "type": "sell",
            "custody_account_id": account,
            "asset_id": self.share,
            "units": units,
            "cash_account_id": self.bank,
            "proceeds": "450.75",
            "currency": "USD",
            "trade_on": DAY,
            **changes,
        }

    def cash(self, type_: str, amount_field: str, **changes: object) -> Json:
        """Cash booked at the bank, in lari named by their currency."""
        return {
            "type": type_,
            "account_id": self.bank,
            "currency": "GEL",
            amount_field: "85.00",
            "booked_on": DAY,
            **changes,
        }

    def restriction(self, type_: str) -> Json:
        return {
            "type": type_,
            "account_id": self.broker,
            "asset_id": self.share,
            "quantity": "2",
            "on": DAY,
            "evidence": 'The notice says "blocked"\nuntil it says otherwise.',
        }

    def share_fee(self) -> Json:
        """A fee paid in shares of the second lot, with every field a fee takes."""
        return {
            "account_id": self.broker,
            "asset_id": self.share,
            "quantity": "0.5",
            "booked_on": NEXT_DAY,
            "lots": [{"lot_id": self.lots[1], "quantity": "0.5"}],
        }

    def disclosed(self, amount: str) -> Json:
        """A part of an income in lari, with every field one takes."""
        return {
            "asset_id": self.fiat("GEL"),
            "amount": amount,
            "account_id": self.bank,
        }


def open_books(
    client: TestClient, identity_provider: IdentityProvider, name: str
) -> Books:
    headers = identity_provider.bearer(name)

    def post(path: str, body: Json) -> str:
        id_: str = created(client.post(path, json=body, headers=headers))["id"]
        return id_

    institution = post(
        INSTITUTIONS, {"name": "Broker B", "type": "broker", "country": "GE"}
    )
    bank, broker, custody = (
        post(
            ACCOUNTS,
            {
                "kind": kind,
                "label": label,
                "tracking_mode": "ledger",
                "institution_id": institution,
                "opened_on": OPENED_ON,
                "allow_negative": True,
            },
        )
        for kind, label in (
            ("bank", "Cash"),
            ("brokerage", "Shares"),
            ("brokerage", "Custody"),
        )
    )
    share = post(
        ASSETS,
        {
            "class": "security",
            "name": "Share S",
            "identifiers": [{"scheme": "isin", "value": ISIN}],
        },
    )
    extractor = ControlledExtractor(client, identity_provider.service_token())
    books = Books(client, extractor, headers, bank, broker, custody, share)
    lots = tuple(
        lot_of(created(books.post(books.buy(account))))
        for account in (broker, broker, custody)
    )
    return replace(books, lots=lots)


@pytest.fixture
def alice(
    client: TestClient, identity_provider: IdentityProvider, empty_queue: None
) -> Books:
    return open_books(client, identity_provider, "alice")


# The operations of each type, with every optional field and with none. A case names
# cash by asset_id where it sets every field, and by currency where it sets none.


@dataclass(frozen=True, slots=True)
class Case:
    full: Callable[[Books], Json]
    bare: Callable[[Books], Json]


def full_income(books: Books, type_: str) -> Json:
    return named(books, books.cash(type_, "net_amount")) | {
        "components": {
            "gross": books.disclosed("100"),
            "withholding": [books.disclosed("10")],
            "fees": [books.disclosed("5")],
        },
        "related_asset_id": books.share,
    }


def full_charge(books: Books, type_: str) -> Json:
    """A charge that books what an income disclosed."""
    income = books.posted(full_income(books, "dividend"))
    amount = {"fee": "5", "tax_withheld": "10"}[type_]
    return named(books, books.cash(type_, "amount", amount=amount)) | {
        "related_operation_id": income
    }


def transfer(books: Books, **changes: object) -> Json:
    return {
        "type": "transfer",
        "from_account_id": books.broker,
        "to_account_id": books.custody,
        "asset_id": books.share,
        "quantity": "4",
        "sent_on": DAY,
        **changes,
    }


def full_transfer(books: Books) -> Json:
    return transfer(
        books,
        received_on=LATER,
        lots=[{"lot_id": books.lots[0], "quantity": "4"}],
        fees=[books.share_fee()],
    )


def bare_fx(books: Books) -> Json:
    leg = {"account_id": books.bank, "booked_on": DAY}
    return {
        "type": "fx",
        "debit": {**leg, "currency": "GEL", "amount": "270"},
        "credit": {**leg, "currency": "USD", "amount": "100"},
    }


def full_fx(books: Books) -> Json:
    exchange = bare_fx(books)
    books.posted(exchange)
    return {
        "type": "fx",
        **{side: named(books, exchange[side]) for side in ("debit", "credit")},
        "fees": [books.share_fee()],
    }


def full_buy(books: Books) -> Json:
    return books.buy(books.broker, settle_on=LATER, fees=[books.share_fee()])


def full_sell(books: Books) -> Json:
    return books.sell(
        books.broker,
        settle_on=LATER,
        lots=[{"lot_id": books.lots[0], "quantity": "3"}],
        fees=[books.share_fee()],
    )


def release(books: Books) -> Json:
    books.posted(books.restriction("restrict"))
    return books.restriction("release")


CASES = {
    "cash_in": Case(
        lambda books: named(books, books.cash("cash_in", "quantity")),
        lambda books: books.cash("cash_in", "quantity"),
    ),
    "cash_out": Case(
        lambda books: named(books, books.cash("cash_out", "quantity")),
        lambda books: books.cash("cash_out", "quantity"),
    ),
    # Two lots could be the ones a bare transfer takes, so it names none.
    "transfer": Case(full_transfer, transfer),
    "fx": Case(full_fx, bare_fx),
    "buy": Case(full_buy, lambda books: books.buy(books.broker)),
    # Only one lot could be the one a bare sale takes, so it is attributed to it.
    "sell": Case(full_sell, lambda books: books.sell(books.custody)),
    "interest": Case(
        lambda books: full_income(books, "interest"),
        lambda books: books.cash("interest", "net_amount"),
    ),
    "dividend": Case(
        lambda books: full_income(books, "dividend"),
        lambda books: books.cash("dividend", "net_amount"),
    ),
    "fee": Case(
        lambda books: full_charge(books, "fee"),
        lambda books: books.cash("fee", "amount"),
    ),
    "tax_withheld": Case(
        lambda books: full_charge(books, "tax_withheld"),
        lambda books: books.cash("tax_withheld", "amount"),
    ),
    "restrict": Case(
        lambda books: books.restriction("restrict"),
        lambda books: books.restriction("restrict"),
    ),
    "release": Case(release, release),
}


# What the request models take. They are the source of the types and of the optional
# fields, so a new one of either has no case until someone writes it.


def request_models() -> dict[str, type[BaseModel]]:
    variants, *_ = get_args(schemas.OperationRequest)
    models: list[type[BaseModel]] = list(get_args(variants))
    return {
        get_args(model.model_fields["type"].annotation)[0]: model for model in models
    }


REQUEST_MODELS = request_models()


def models_in(annotation: object) -> Iterator[type[BaseModel]]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        yield annotation
    for argument in get_args(annotation):
        yield from models_in(argument)


def optional_fields(model: type[BaseModel], place: str = "") -> set[str]:
    """The path of each field a body may leave out, those of its parts included."""
    found: set[str] = set()
    for name, field in model.model_fields.items():
        if not field.is_required():
            found.add(f"{place}{name}")
        for part in models_in(field.annotation):
            found |= optional_fields(part, f"{place}{name}.")
    return found


def fields_set(body: Json, place: str = "") -> set[str]:
    """The path of each field ``body`` has, in the form of ``optional_fields``."""
    found: set[str] = set()
    for name, value in body.items():
        found.add(f"{place}{name}")
        parts = cast(list[object], value) if isinstance(value, list) else [value]
        for part in parts:
            if isinstance(part, dict):
                found |= fields_set(cast(Json, part), f"{place}{name}.")
    return found


def beside_an_asset(paths: set[str]) -> set[str]:
    """Each ``currency`` that a body with the asset at its side can't have."""
    return {
        f"{path.removesuffix('asset_id')}currency"
        for path in paths
        if path.endswith("asset_id")
    }


def in_every_part(body: Json, change: Callable[[Json], Json]) -> Json:
    """``body`` with ``change`` made to it and to each object inside it."""

    def changed(value: Any) -> Any:
        if isinstance(value, dict):
            return in_every_part(cast(Json, value), change)
        if isinstance(value, list):
            return [changed(part) for part in cast(list[object], value)]
        return value

    return change({name: changed(value) for name, value in body.items()})


def named(books: Books, body: Json) -> Json:
    """``body`` as its facts name cash: by its asset, but a sale's by its currency."""

    def by_asset(part: Json) -> Json:
        if "currency" not in part or part.get("type") == "sell":
            return part
        kept = {name: value for name, value in part.items() if name != "currency"}
        return {**kept, "asset_id": books.fiat(part["currency"])}

    return in_every_part(body, by_asset)


def without_empty(body: Json) -> Json:
    """``body`` without the fields that say nothing."""
    return in_every_part(
        body, lambda part: {name: value for name, value in part.items() if value}
    )


# The round trip.


def unchanged(operation: Json) -> Json:
    """What a correction with the operation's own facts leaves as it was."""
    return {
        name: value
        for name, value in operation.items()
        if name not in ("revision", "revisions")
    }


def renamed(body: Json, old: str, new: str) -> Json:
    """``body`` with the ID ``new`` wherever ``old`` was."""
    changed: Json = json.loads(json.dumps(body).replace(old, new))
    return changed


def assert_round_trip(books: Books, operation_id: str) -> None:
    """Sending an active operation's facts back as ``replace`` states them again."""
    before, held = books.operation(operation_id), books.holdings()

    reply = created(
        books.correct(operation_id, before["revision"], replace=before["facts"])
    )

    after = books.operation(operation_id)
    assert reply["operation"] == after
    assert after["revision"] == before["revision"] + 1
    *earlier, restated = after["revisions"]
    assert earlier == before["revisions"]
    assert (restated["kind"], restated["reason"]) == ("replace", REASON)
    assert restated["payload"] == earlier[-1]["payload"]
    assert reply["balances"] != []
    assert all(change["before"] == change["after"] for change in reply["balances"])
    if before["type"] == "buy":
        # Each correction of a buy opens a lot (docs/accounting.md#corrections), so
        # its ID is new. Everything else about the lot is as it was.
        old, new = lot_of(before), lot_of(after)
        assert old != new
        before, held = renamed(before, old, new), renamed(held, old, new)
    assert unchanged(after) == unchanged(before)
    assert books.holdings() == held


@pytest.mark.parametrize("type_", REQUEST_MODELS)
def test_facts_with_every_optional_field_round_trip(alice: Books, type_: str) -> None:
    body = CASES[type_].full(alice)
    optional, stated = optional_fields(REQUEST_MODELS[type_]), fields_set(body)
    assert optional - stated == optional & beside_an_asset(stated), (
        f"The full case of {type_} leaves an optional field out."
    )
    operation = alice.posted(body)

    facts = alice.operation(operation)["facts"]

    assert without_empty(facts) == body
    assert_round_trip(alice, operation)


@pytest.mark.parametrize("type_", REQUEST_MODELS)
def test_facts_with_no_optional_field_round_trip(alice: Books, type_: str) -> None:
    body = CASES[type_].bare(alice)
    optional, stated = optional_fields(REQUEST_MODELS[type_]), fields_set(body)
    assert {path.split(".")[-1] for path in optional & stated} <= {"currency"}, (
        f"The bare case of {type_} sets an optional field."
    )
    operation = alice.posted(body)

    facts = alice.operation(operation)["facts"]

    assert without_empty(facts) == named(alice, body)
    assert_round_trip(alice, operation)


def test_a_small_quantity_comes_back_as_it_was_sent(alice: Books) -> None:
    operation = alice.posted(alice.cash("cash_in", "quantity", quantity="0.0000001"))

    found = alice.operation(operation)

    # The payload keeps the exponent that a request refuses.
    assert found["revisions"][0]["payload"]["quantity"] == "1E-7"
    assert found["facts"]["quantity"] == "0.0000001"
    assert_round_trip(alice, operation)


@pytest.mark.parametrize("type_", ["fee", "tax_withheld"])
async def test_a_charge_sent_back_books_the_same_component(
    api_uow: UnitOfWork, alice: Books, type_: str
) -> None:
    charge = alice.posted(full_charge(alice, type_))

    assert_round_trip(alice, charge)

    async with api_uow.owner_transaction(owner_of(alice)) as session:
        links = await session.execute(
            select(
                operation_links.c.related_operation_id, operation_links.c.component_id
            ).where(operation_links.c.operation_id == UUID(charge))
        )
        original, restated = (tuple(link) for link in links)
    assert original == restated
    assert None not in original


def owner_of(books: Books) -> OwnerId:
    return OwnerId(UUID(books.got(ME)["id"]))


# What an import posts, each item cited by a row of its own.


def row(type_: str, direction: str | None, **fields: object) -> Json:
    """A row of 100 lari at the bank, unless ``fields`` say otherwise."""
    return {
        "kind": "operation",
        "type": type_,
        "account_ref": "bank",
        "booked_on": DAY,
        "amount": "100",
        "currency": "GEL",
        "direction": direction,
        **fields,
    }


def income_row(type_: str, **fields: object) -> Json:
    components = [
        {"component": kind, "amount": amount, "currency": "GEL"}
        for kind, amount in (("gross", "100"), ("withholding", "10"), ("fee", "5"))
    ]
    return row(type_, "in", amount="85", components=components, **fields)


def share_row(type_: str, direction: str | None, **fields: object) -> Json:
    """A row that moves 4 shares at the broker."""
    units = {"amount": None, "currency": None, "asset_hint": ISIN, "quantity": "4"}
    return row(type_, direction, **{"account_ref": "broker", **units, **fields})


def import_of(books: Books, *rows: Json) -> str:
    accounts = {"bank": books.bank, "broker": books.broker, "custody": books.custody}
    return import_items(books.client, books.extractor, books.headers, accounts, rows)


def imported(books: Books, *rows: Json) -> str:
    """The one operation that a commit of the rows posts."""
    [operation] = committed(books.client, books.headers, import_of(books, *rows))[
        "operation_ids"
    ]
    return str(operation)


def imported_transfer_with_a_fee_on_the_way(books: Books) -> str:
    job = import_of(
        books,
        share_row("transfer", "out", counter_account_ref="custody"),
        share_row(
            "transfer",
            "in",
            account_ref="custody",
            counter_account_ref="broker",
            quantity="3.5",
            booked_on=LATER,
        ),
    )
    sent, received = items_of(books.client, books.headers, job)
    review(
        books.client,
        books.headers,
        job,
        sent,
        decision="create",
        with_item_id=received["id"],
    )
    [operation] = committed(books.client, books.headers, job)["operation_ids"]
    return str(operation)


def imported_pending_transfer(books: Books) -> str:
    return imported(books, share_row("transfer", "out", counter_account_ref="custody"))


def completed_by_an_import(books: Books) -> str:
    """A transfer whose sending one import posted, and whose receipt another adds."""
    sent = imported_pending_transfer(books)
    receipt = share_row(
        "transfer",
        "in",
        account_ref="custody",
        counter_account_ref="broker",
        booked_on=LATER,
    )
    result = committed(books.client, books.headers, import_of(books, receipt))
    assert (result["created"], result["linked"]) == (0, 1)
    assert books.operation(sent)["facts"]["received_on"] == LATER
    return sent


def imported_release(books: Books) -> str:
    books.posted(books.restriction("restrict"))
    return imported(books, share_row("release", None, quantity="2"))


IMPORTED: dict[str, Callable[[Books], str]] = {
    "cash_in": lambda books: imported(books, row("cash_in", "in")),
    "cash_out": lambda books: imported(books, row("cash_out", "out")),
    "joined exchange": lambda books: imported(
        books,
        row("fx", "out", amount="270", external_id="FX-1"),
        row("fx", "in", currency="USD", external_id="FX-1"),
    ),
    "joined transfer with a fee on the way": imported_transfer_with_a_fee_on_the_way,
    "pending transfer": imported_pending_transfer,
    "completed transfer": completed_by_an_import,
    "buy": lambda books: imported(
        books, row("buy", "out", asset_hint=ISIN, quantity="4")
    ),
    "sell": lambda books: imported(
        books, row("sell", "in", asset_hint=ISIN, quantity="4", account_ref="custody")
    ),
    "interest with components": lambda books: imported(books, income_row("interest")),
    "dividend with components": lambda books: imported(
        books, income_row("dividend", asset_hint=ISIN)
    ),
    "fee": lambda books: imported(books, row("fee", "out")),
    "tax_withheld": lambda books: imported(books, row("tax_withheld", "out")),
    "restrict": lambda books: imported(
        books, share_row("restrict", None, description="Blocked by a pledge")
    ),
    "release": imported_release,
}


@pytest.mark.parametrize("post", IMPORTED.values(), ids=IMPORTED)
def test_facts_of_an_imported_operation_round_trip(
    alice: Books, post: Callable[[Books], str]
) -> None:
    operation = post(alice)

    assert alice.operation(operation)["evidence"] != []
    assert_round_trip(alice, operation)


# Which revision's facts.


def test_after_two_corrections_the_facts_are_the_latest(alice: Books) -> None:
    operation = alice.posted(alice.cash("cash_in", "quantity"))
    second = alice.cash("cash_in", "quantity", quantity="90")
    created(alice.correct(operation, 1, replace=second))

    third = alice.cash("interest", "net_amount", net_amount="95")
    corrected = created(alice.correct(operation, 2, replace=third))

    found = alice.operation(operation)
    assert corrected["operation"] == found
    assert without_empty(found["facts"]) == named(alice, third)
    assert_round_trip(alice, operation)


def test_a_voided_operation_shows_what_it_stated_last(alice: Books) -> None:
    operation = alice.posted(full_sell(alice))
    created(
        alice.correct(operation, 1, replace={**full_sell(alice), "proceeds": "460"})
    )
    stated = alice.operation(operation)

    once = created(alice.correct(operation, 2, void=True))["operation"]
    twice = created(alice.correct(operation, 3, void=True))["operation"]

    assert stated["facts"]["proceeds"] == "460"
    assert (once["status"], twice["status"]) == ("voided", "voided")
    assert once["facts"] == twice["facts"] == stated["facts"]
    assert alice.operation(operation) == twice
    assert twice["revisions"][-1]["payload"] == {}


def test_the_facts_of_a_voided_operation_make_it_active_again(alice: Books) -> None:
    operation = alice.posted(full_sell(alice))
    stated, held = alice.operation(operation), alice.holdings()
    voided = created(alice.correct(operation, 1, void=True))["operation"]

    restored = created(alice.correct(operation, 2, replace=voided["facts"]))

    assert unchanged(restored["operation"]) == unchanged(stated)
    assert restored["operation"]["status"] == "active"
    assert alice.holdings() == held


def test_the_facts_of_a_voided_operation_post_a_new_one(alice: Books) -> None:
    operation = alice.posted(full_sell(alice))
    stated = alice.operation(operation)
    voided = created(alice.correct(operation, 1, void=True))["operation"]

    again = created(alice.post(voided["facts"]))

    assert again["id"] != operation
    assert again["movements"] == stated["movements"]
    assert alice.operation(again["id"])["facts"] == stated["facts"]
    assert alice.operation(operation)["status"] == "voided"


async def test_a_field_added_after_the_payload_was_written_has_its_default(
    api_uow: UnitOfWork, alice: Books
) -> None:
    """A fee posted before charges named the operation they relate to."""
    fee = named(alice, alice.cash("fee", "amount"))
    payload = {name: value for name, value in fee.items() if name != "type"}
    owner, operation = owner_of(alice), new_id()
    of_a_fee = {"owner_id": owner, "type": "fee"}
    async with api_uow.owner_transaction(owner) as session:
        await session.execute(
            insert(operations).values(
                **of_a_fee,
                id=operation,
                current_revision=1,
                status="active",
                occurred_on=date.fromisoformat(DAY),
            )
        )
        await session.execute(
            insert(operation_revisions).values(
                **of_a_fee,
                id=new_id(),
                operation_id=operation,
                revision=1,
                kind="original",
                payload=payload,
            )
        )

    found = alice.operation(str(operation))

    assert found["revisions"][0]["payload"] == payload
    assert found["facts"] == fee


# What sending the facts back doesn't get around.


def test_a_buy_whose_lot_was_sold_from_cannot_be_corrected_with_its_own_facts(
    alice: Books,
) -> None:
    """Any correction of a buy opens a new lot, so the sale would lose its own."""
    bought = alice.posted(alice.buy(alice.broker))
    lot = lot_of(alice.operation(bought))
    sold = alice.posted(
        alice.sell(alice.broker, lots=[{"lot_id": lot, "quantity": "3"}])
    )
    before = alice.operation(bought)

    response = alice.correct(bought, 1, replace=before["facts"])

    error = refused(response, 409, "lot_allocation_conflict")
    assert error["operation_ids"] == [sold]
    assert alice.operation(bought) == before


def test_boris_gets_404_for_alices_operation(
    alice: Books, client: TestClient, identity_provider: IdentityProvider
) -> None:
    operation = alice.posted(alice.sell(alice.custody))
    facts = alice.operation(operation)["facts"]
    boris = replace(alice, headers=identity_provider.bearer("boris"))

    read = client.get(f"{OPERATIONS}/{operation}", headers=boris.headers)
    corrected = boris.correct(operation, 1, replace=facts)

    refused(read, 404, "not_found")
    refused(corrected, 404, "not_found")


# The contract.


def violations(schema: str, instance: Json) -> list[str]:
    contract: Json = json.loads(CONTRACT_FILE.read_bytes())
    validator = Draft202012Validator(
        {
            "$ref": f"#/components/schemas/{schema}",
            "components": contract["components"],
        }
    )
    # The stubs leave the deprecated overload's parameter untyped.
    errors = validator.iter_errors(instance)  # pyright: ignore[reportUnknownMemberType]
    return [f"{error.json_path}: {error.message}" for error in errors]


async def test_an_answer_replayed_from_before_facts_keeps_to_the_contract(
    api_uow: UnitOfWork, alice: Books
) -> None:
    operation = alice.posted(alice.sell(alice.custody))
    facts = alice.operation(operation)["facts"]
    answer = created(alice.correct(operation, 1, key="correct-1", replace=facts))
    before_facts = {
        **answer,
        "operation": {
            name: value
            for name, value in answer["operation"].items()
            if name != "facts"
        },
    }
    async with api_uow.owner_transaction(owner_of(alice)) as session:
        await session.execute(
            update(idempotency_keys)
            .where(idempotency_keys.c.key == "correct-1")
            .values(response=before_facts)
        )

    replayed = alice.correct(operation, 1, key="correct-1", replace=facts)

    assert replayed.headers["Idempotent-Replayed"] == "true"
    assert created(replayed) == before_facts
    assert violations("Correction", before_facts) == []
    assert violations("Correction", answer) == []
    assert violations("OperationDetail", alice.operation(operation)) == []

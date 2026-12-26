"""Fiat assets: one per owner and currency, created on first use."""

import asyncio
import json
import queue
import threading
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass
from datetime import date
from functools import partial
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient

from src.catalog import schemas as catalog_schemas
from src.catalog import service as catalog
from src.catalog.repository import ensure_fiat_assets, list_assets
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from src.ledger import schemas as ledger_schemas
from src.ledger import service as ledger
from src.portfolio import schemas as portfolio_schemas
from src.portfolio import service as portfolio

if TYPE_CHECKING:
    from conftest import IdentityProvider, MakeUser

ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
WALLET = {"kind": "wallet", "label": "Wallet", "tracking_mode": "ledger"}
RACES = 20
RACERS = 4

type Json = dict[str, Any]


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
    threads = [threading.Thread(target=request) for _ in range(RACERS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


async def ensure_at_once(uow: UnitOfWork, owner: OwnerId) -> list[UUID | None]:
    barrier = asyncio.Barrier(RACERS)

    async def ensure() -> UUID | None:
        await barrier.wait()
        async with uow.owner_transaction(owner) as session:
            return (await ensure_fiat_assets(session, owner, ["GEL"])).get("GEL")

    return await asyncio.gather(*(ensure() for _ in range(RACERS)))


def open_accounts_at_once(
    live_server: str, headers: dict[str, str], currencies: list[str]
) -> list[int]:
    """Every other request lists the currencies in reverse."""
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


OPERATIONS = "/api/v1/operations"
SNAPSHOTS = "/api/v1/balance-snapshots"
QUOTES = "/api/v1/quotes"
DAY = "2026-11-02"
CLOSED_ON = "2026-10-01"


@dataclass(frozen=True, slots=True)
class Book:
    """An owner who has used GEL only. ``overdraft`` may go below zero, ``strict``
    may not, and ``closed`` was closed before DAY. ``custody`` holds shares."""

    headers: dict[str, str]
    overdraft: str
    strict: str
    closed: str
    custody: str
    share: str


def open_book(client: TestClient, headers: dict[str, str]) -> Book:
    def account(label: str, **changes: object) -> str:
        body = {**WALLET, "label": label, "currencies": ["GEL"], **changes}
        return str(created(client.post(ACCOUNTS, json=body, headers=headers))["id"])

    share_body = {"class": "security", "name": "Share S"}
    share = str(created(client.post(ASSETS, json=share_body, headers=headers))["id"])
    closed, custody = account("Closed"), account("Custody")
    closing = client.patch(
        f"{ACCOUNTS}/{closed}", json={"closed_on": CLOSED_ON}, headers=headers
    )
    assert closing.status_code == 200, closing.text
    shares = {
        "type": "cash_in",
        "account_id": custody,
        "asset_id": share,
        "quantity": "100",
        "booked_on": DAY,
    }
    created(client.post(OPERATIONS, json=shares, headers=headers))
    return Book(
        headers=headers,
        overdraft=account("Overdraft", allow_negative=True),
        strict=account("Current"),
        closed=closed,
        custody=custody,
        share=share,
    )


@pytest.fixture
def book(client: TestClient, alice: dict[str, str]) -> Book:
    return open_book(client, alice)


def itemised(account: str, *currencies: str) -> list[Json]:
    return [
        {"account_id": account, "currency": code, "quantity": "1"}
        for code in currencies
    ]


def exchange(book: Book, account: str) -> Json:
    return {
        "type": "fx",
        "debit": {
            "account_id": account,
            "currency": "USD",
            "amount": "10",
            "booked_on": DAY,
        },
        "credit": {
            "account_id": account,
            "currency": "EUR",
            "amount": "9",
            "booked_on": DAY,
        },
        "fees": itemised(account, "CHF"),
    }


def income(kind: str) -> Callable[[Book, str], Json]:
    def body(book: Book, account: str) -> Json:
        return {
            "type": kind,
            "account_id": account,
            "currency": "USD",
            "net_amount": "7",
            "booked_on": DAY,
            "components": {
                "gross": {"currency": "EUR", "amount": "10"},
                "withholding": [
                    {"currency": "CHF", "amount": "1"},
                    {"currency": "JPY", "amount": "1", "account_id": account},
                ],
                "fees": [{"currency": "GBP", "amount": "1"}],
            },
        }

    return body


def charge(kind: str) -> Callable[[Book, str], Json]:
    def body(book: Book, account: str) -> Json:
        return {
            "type": kind,
            "account_id": account,
            "currency": "USD",
            "amount": "2",
            "booked_on": DAY,
        }

    return body


def transfer(book: Book, account: str) -> Json:
    return {
        "type": "transfer",
        "from_account_id": book.custody,
        "to_account_id": book.overdraft,
        "asset_id": book.share,
        "quantity": "3",
        "sent_on": DAY,
        "received_on": DAY,
        "fees": itemised(account, "USD", "EUR"),
    }


def trade(book: Book, account: str) -> Json:
    return {
        "custody_account_id": book.custody,
        "asset_id": book.share,
        "units": "3",
        "cash_account_id": account,
        "trade_on": DAY,
    }


def buy(book: Book, account: str) -> Json:
    return {
        "type": "buy",
        **trade(book, account),
        "trade_amount": "30",
        "trade_currency": "USD",
        "fees": itemised(account, "EUR"),
    }


def sell(book: Book, account: str) -> Json:
    return {
        "type": "sell",
        **trade(book, account),
        "proceeds": "30",
        "currency": "USD",
        "fees": itemised(account, "EUR", "CHF"),
    }


def snapshot(book: Book, account: str) -> Json:
    return {
        "account_id": account,
        "currency": "USD",
        "observed_on": DAY,
        "quantity": "50",
        "purpose": "opening",
        "source": "Statement of Bank A",
    }


def quote(book: Book, account: str) -> Json:
    return {
        "currency": "USD",
        "quote_currency": "GEL",
        "quoted_on": DAY,
        "price": "2.70",
        "source": "Rate of Bank A",
    }


@dataclass(frozen=True, slots=True)
class Case:
    """A command that names currencies its owner hasn't used, with its cash at the
    account given, and what each asset ID of its answer stands for, in order."""

    path: str
    body: Callable[[Book, str], Json]
    answered: list[str]


SHARE = "the share"
INCOME = ["USD", "EUR", "CHF", "JPY", "GBP"]
OPERATION_CASES = {
    "fx": Case(OPERATIONS, exchange, ["USD", "EUR", "CHF"]),
    "interest": Case(OPERATIONS, income("interest"), INCOME),
    "dividend": Case(OPERATIONS, income("dividend"), INCOME),
    "fee": Case(OPERATIONS, charge("fee"), ["USD"]),
    "tax_withheld": Case(OPERATIONS, charge("tax_withheld"), ["USD"]),
    "transfer": Case(OPERATIONS, transfer, [SHARE, SHARE, "USD", "EUR"]),
    "buy": Case(OPERATIONS, buy, [SHARE, "USD", "EUR"]),
    "sell": Case(OPERATIONS, sell, [SHARE, "USD", "EUR", "CHF"]),
}
CASES = OPERATION_CASES | {
    "snapshot": Case(SNAPSHOTS, snapshot, ["USD"]),
    "quote": Case(QUOTES, quote, ["USD"]),
}


def assets_named(answer: Json) -> list[str]:
    """The asset of each leg, each followed by those of its components, or the one
    asset that a snapshot or a quote is of."""
    if "movements" not in answer:
        return [answer["asset_id"]]
    return [
        part["asset_id"]
        for leg in answer["movements"]
        for part in (leg, *leg["components"])
    ]


def meaning(client: TestClient, book: Book) -> dict[str, str]:
    """What each asset ID stands for: the share, or a currency."""
    return {
        book.share: SHARE,
        **{
            str(asset["id"]): str(asset["fiat_code"])
            for asset in fiat_assets(client, book.headers)
        },
    }


def assert_made(client: TestClient, book: Book, answer: Json, case: Case) -> None:
    """One fiat asset of each currency named, and the answer names it."""
    known = meaning(client, book)
    codes = [asset["fiat_code"] for asset in fiat_assets(client, book.headers)]
    used = {named for named in case.answered if named != SHARE}

    assert [known[asset_id] for asset_id in assets_named(answer)] == case.answered
    assert sorted(map(str, codes)) == sorted({"GEL"} | used)


@pytest.mark.parametrize("name", CASES)
def test_a_command_makes_the_fiat_assets_of_the_currencies_it_names(
    client: TestClient, book: Book, name: str
) -> None:
    case = CASES[name]

    answer = created(
        client.post(
            case.path, json=case.body(book, book.overdraft), headers=book.headers
        )
    )

    assert_made(client, book, answer, case)


def correction(client: TestClient, book: Book, replacement: Json) -> httpx2.Response:
    """Replace a GEL deposit posted for it."""
    deposit = {
        "type": "cash_in",
        "account_id": book.strict,
        "currency": "GEL",
        "quantity": "5",
        "booked_on": DAY,
    }
    posted = created(client.post(OPERATIONS, json=deposit, headers=book.headers))
    body = {"expected_revision": 1, "reason": "Wrong type", "replace": replacement}
    return client.post(
        f"{OPERATIONS}/{posted['id']}/corrections", json=body, headers=book.headers
    )


@pytest.mark.parametrize("name", OPERATION_CASES)
def test_a_correction_makes_the_fiat_assets_of_the_currencies_it_names(
    client: TestClient, book: Book, name: str
) -> None:
    case = OPERATION_CASES[name]

    corrected: Json = created(correction(client, book, case.body(book, book.overdraft)))

    assert_made(client, book, corrected["operation"], case)


def naming_assets(body: Json, ids: Mapping[str, str]) -> Json:
    """The body with each ``currency`` that stands in place of an ``asset_id``
    replaced by its asset. A trade's own currency doesn't."""

    def named(part: Json) -> Json:
        if "currency" in part and "asset_id" not in part:
            part["asset_id"] = ids[part.pop("currency")]
        return part

    changed: Json = json.loads(json.dumps(body), object_hook=named)
    return changed


def without_identity(record: Json) -> Json:
    """What two records of the same facts share: a buy opens a lot of its own."""
    legs = [
        {**leg, "lots": [{**lot, "lot_id": None} for lot in leg["lots"]]}
        for leg in record.get("movements", [])
    ]
    own = {"id", "recorded_at", "revisions"}
    return {key: value for key, value in record.items() if key not in own} | {
        "movements": legs
    }


@pytest.mark.parametrize("name", OPERATION_CASES)
def test_an_asset_and_its_currency_post_the_same_payload_and_legs(
    client: TestClient, book: Book, name: str
) -> None:
    by_currency = OPERATION_CASES[name].body(book, book.overdraft)

    def posted(body: Json) -> Json:
        operation = created(client.post(OPERATIONS, json=body, headers=book.headers))
        found = client.get(f"{OPERATIONS}/{operation['id']}", headers=book.headers)
        detail: Json = found.json()
        return detail

    first = posted(by_currency)
    ids = {code: asset_id for asset_id, code in meaning(client, book).items()}
    by_asset = naming_assets(by_currency, ids)
    second = posted(by_asset)

    assert by_asset != by_currency
    assert second["revisions"][0]["payload"] == first["revisions"][0]["payload"]
    assert "currency" not in first["revisions"][0]["payload"]
    assert without_identity(second) == without_identity(first)


def refused_body(book: Book, case: Case, foreign: str) -> Json:
    """One part names its asset too, and every other currency is right."""
    body = case.body(book, book.overdraft)
    part = body if "fees" not in body else body["fees"][0]
    part["asset_id"] = book.share
    return body


def refused_plan(book: Book, case: Case, foreign: str) -> Json:
    """An amount the plan refuses, or for a snapshot and a quote their own rule."""
    body = case.body(book, book.overdraft)
    amounts = ("quantity", "units", "net_amount", "amount", "price")
    if "debit" in body:
        body["debit"]["amount"] = "0"
    elif "observed_on" in body:
        body["blocked"] = "-1"
    else:
        body[next(name for name in amounts if name in body)] = "0"
    return body


def refused_invariants(book: Book, case: Case, foreign: str) -> Json:
    """Cash the account doesn't have. Income only adds, so no balance refuses it,
    but its account's closing day does."""
    if "net_amount" in case.body(book, book.closed):
        return case.body(book, book.closed)
    body = case.body(book, book.strict)
    if "observed_on" in body:
        body["quantity"] = "-50"
    return body


def refused_account(book: Book, case: Case, foreign: str) -> Json:
    return case.body(book, foreign)


REFUSALS: dict[str, tuple[Callable[[Book, Case, str], Json], set[str]]] = {
    "body": (refused_body, {"ambiguous_asset"}),
    "plan": (refused_plan, {"not_positive", "below_zero"}),
    "invariants": (refused_invariants, {"insufficient_quantity", "account_closed"}),
    "foreign_account": (refused_account, {"not_found"}),
}
# A quote is of no account, and changes no balance.
REFUSED_CASES = [
    (name, refusal)
    for name in CASES
    for refusal in REFUSALS
    if name != "quote" or refusal in ("body", "plan")
]


def refusal_reason(response: httpx2.Response) -> str:
    """The one reason of the refusal, its field's if it names one."""
    error: Json = response.json()["error"]
    if error["reason"] != "validation_error":
        return str(error["reason"])
    [field] = error["fields"]
    return str(field["reason"])


@pytest.mark.parametrize(("name", "refusal"), REFUSED_CASES)
def test_a_refused_command_makes_no_fiat_asset(
    client: TestClient, book: Book, boris: dict[str, str], name: str, refusal: str
) -> None:
    case = CASES[name]
    refused, reasons = REFUSALS[refusal]
    body = refused(book, case, open_book(client, boris).overdraft)
    before = client.get(ASSETS, headers=book.headers).json()

    response = client.post(case.path, json=body, headers=book.headers)

    assert refusal_reason(response) in reasons
    assert client.get(ASSETS, headers=book.headers).json() == before


@pytest.mark.parametrize(
    ("name", "refusal"),
    [(name, refusal) for name, refusal in REFUSED_CASES if name in OPERATION_CASES],
)
def test_a_refused_correction_makes_no_fiat_asset(
    client: TestClient, book: Book, boris: dict[str, str], name: str, refusal: str
) -> None:
    refused, reasons = REFUSALS[refusal]
    body = refused(book, OPERATION_CASES[name], open_book(client, boris).overdraft)
    before = client.get(ASSETS, headers=book.headers).json()

    response = correction(client, book, body)

    assert refusal_reason(response) in reasons
    assert client.get(ASSETS, headers=book.headers).json() == before


def test_a_stale_correction_makes_no_fiat_asset(client: TestClient, book: Book) -> None:
    replacement = exchange(book, book.overdraft)
    posted = created(client.post(OPERATIONS, json=replacement, headers=book.headers))
    before = client.get(ASSETS, headers=book.headers).json()
    replacement["credit"]["currency"] = "SEK"
    body = {"expected_revision": 2, "reason": "Wrong leg", "replace": replacement}

    response = client.post(
        f"{OPERATIONS}/{posted['id']}/corrections", json=body, headers=book.headers
    )

    assert refusal_reason(response) == "stale_revision"
    assert client.get(ASSETS, headers=book.headers).json() == before


async def open_overdraft(uow: UnitOfWork, owner: OwnerId) -> UUID:
    """An account whose owner has used no currency yet."""
    account = catalog_schemas.NewAccount.model_validate(
        {**WALLET, "allow_negative": True}
    )
    return (await catalog.create_account(uow, owner, account, date(2026, 12, 1))).id


def exchanged(account: UUID, sold: str, bought: str) -> ledger_schemas.FxRequest:
    def leg(currency: str) -> Json:
        return {
            "account_id": str(account),
            "currency": currency,
            "amount": "10",
            "booked_on": DAY,
        }

    return ledger_schemas.FxRequest.model_validate(
        {"type": "fx", "debit": leg(sold), "credit": leg(bought)}
    )


async def at_once(*commands: Callable[[], Coroutine[Any, Any, object]]) -> None:
    """Run each command in a transaction of its own, released together."""
    barrier = asyncio.Barrier(len(commands))

    async def released(command: Callable[[], Coroutine[Any, Any, object]]) -> None:
        await barrier.wait()
        await command()

    await asyncio.gather(*map(released, commands))


async def currencies_held(uow: UnitOfWork, owner: OwnerId) -> list[str | None]:
    """The code of each fiat asset the owner has, one for each asset."""
    async with uow.owner_transaction(owner) as session:
        return [
            asset.fiat_code for asset in await list_assets(session, "fiat", None, None)
        ]


async def test_a_quote_a_snapshot_and_an_exchange_at_once_make_one_fiat_asset(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    for attempt in range(RACES):
        owner = await make_user(f"user-of-usd-{attempt}")
        account = await open_overdraft(api_uow, owner)
        rate = portfolio_schemas.QuoteRequest.model_validate(
            {
                "currency": "USD",
                "quote_currency": "GEL",
                "quoted_on": DAY,
                "price": "2.70",
                "source": "Rate of Bank A",
            }
        )
        balance = ledger_schemas.SnapshotRequest.model_validate(
            {
                "account_id": str(account),
                "currency": "USD",
                "observed_on": DAY,
                "quantity": "50",
                "purpose": "statement",
                "source": "Statement of Bank A",
            }
        )

        await at_once(
            partial(portfolio.record_quote, api_uow, owner, rate),
            partial(ledger.record_snapshot, api_uow, owner, balance),
            partial(
                ledger.create_operation,
                api_uow,
                owner,
                exchanged(account, "USD", "GEL"),
            ),
        )

        held = await currencies_held(api_uow, owner)
        assert sorted(map(str, held)) == ["GEL", "USD"], f"race {attempt}"


async def test_two_opposite_exchanges_at_once_make_both_fiat_assets(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    """Each needs both currencies, named the other way round: neither waits for the
    other in turn."""
    for attempt in range(RACES):
        owner = await make_user(f"exchanger-{attempt}")
        account = await open_overdraft(api_uow, owner)

        await at_once(
            partial(
                ledger.create_operation,
                api_uow,
                owner,
                exchanged(account, "USD", "GEL"),
            ),
            partial(
                ledger.create_operation,
                api_uow,
                owner,
                exchanged(account, "GEL", "USD"),
            ),
        )

        held = await currencies_held(api_uow, owner)
        posted = await ledger.list_operations(
            api_uow, owner, ledger_schemas.OperationFilters(), None
        )
        assert sorted(map(str, held)) == ["GEL", "USD"], f"race {attempt}"
        assert len(posted) == 2, f"race {attempt}"

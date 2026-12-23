"""A12 (spec §8): isolation through the API and the extraction service.

Covers the catalog, the ledger, uploaded files, and the matching, the review and the
commit of an import's draft.
"""

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient

from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork
from support.controlled_extractor import ControlledExtractor
from support.drafts import (
    Draft,
    commit_by_hand,
    committed,
    drafts,
    extract,
    items_of,
    record_source,
    send_commit,
)

if TYPE_CHECKING:
    from conftest import IdentityProvider, OwnerStorage

INSTITUTIONS = "/api/v1/institutions"
ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
OPERATIONS = "/api/v1/operations"
SNAPSHOTS = "/api/v1/balance-snapshots"
POSITIONS = "/api/v1/positions"
LOTS = "/api/v1/lots"
QUOTES = "/api/v1/quotes"
SUMMARY = "/api/v1/portfolio/summary"
IMPORTS = "/api/v1/imports"
ME = "/api/v1/auth/me"
STATEMENT = b"date,description,amount,currency\n2026-10-02,Deposit,2000.00,GEL\n"
AS_OF = "2026-10-31"
BANK_A = {"name": "Bank A", "type": "bank", "country": "GE"}
DEPOSIT = {"kind": "term_deposit", "label": "Deposit", "tracking_mode": "ledger"}
PENSION = {"kind": "pension", "label": "Pension", "tracking_mode": "snapshot"}
TERMS = {"effective_on": "2026-10-02", "rate": "4.00", "rate_unit": "percent_per_year"}
SHARE = {
    "class": "security",
    "name": "Share S",
    "identifiers": [{"scheme": "isin", "value": "XS0000000017"}],
}


def created(response: httpx2.Response) -> dict[str, object]:
    assert response.status_code == 201, response.text
    body: dict[str, object] = response.json()
    return body


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def boris(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("boris")


@pytest.fixture
def alices_bank(client: TestClient, alice: dict[str, str]) -> dict[str, object]:
    return created(client.post(INSTITUTIONS, json=BANK_A, headers=alice))


@pytest.fixture
def alices_deposit(
    client: TestClient, alice: dict[str, str], alices_bank: dict[str, object]
) -> dict[str, object]:
    body = {**DEPOSIT, "institution_id": alices_bank["id"], "currencies": ["GEL"]}
    return created(client.post(ACCOUNTS, json=body, headers=alice))


@pytest.fixture
def alices_share(client: TestClient, alice: dict[str, str]) -> dict[str, object]:
    return created(client.post(ASSETS, json=SHARE, headers=alice))


@pytest.mark.parametrize(
    ("method", "collection", "change"),
    [
        ("GET", INSTITUTIONS, None),
        ("PATCH", INSTITUTIONS, {"name": "Bank B"}),
        ("GET", ACCOUNTS, None),
        ("PATCH", ACCOUNTS, {"label": "Mine now"}),
        ("PATCH", ACCOUNTS, {"closed_on": "2026-11-30"}),
        ("PATCH", ACCOUNTS, {"terms": TERMS}),
        ("GET", ASSETS, None),
        ("PATCH", ASSETS, {"name": "Mine now"}),
        ("PATCH", ASSETS, {"identifiers": []}),
    ],
    ids=[
        "get-institution",
        "rename-institution",
        "get-account",
        "rename",
        "close",
        "add-terms",
        "get-asset",
        "rename-asset",
        "clear-identifiers",
    ],
)
def test_boris_gets_for_alices_record_the_404_of_a_record_that_does_not_exist(
    client: TestClient,
    alice: dict[str, str],
    boris: dict[str, str],
    alices_bank: dict[str, object],
    alices_deposit: dict[str, object],
    alices_share: dict[str, object],
    method: str,
    collection: str,
    change: dict[str, object] | None,
) -> None:
    alices = {
        INSTITUTIONS: alices_bank,
        ACCOUNTS: alices_deposit,
        ASSETS: alices_share,
    }[collection]

    foreign = client.request(
        method, f"{collection}/{alices['id']}", json=change, headers=boris
    )
    missing = client.request(
        method, f"{collection}/{new_id()}", json=change, headers=boris
    )

    assert foreign.status_code == 404
    assert foreign.json() == missing.json()
    assert client.get(f"{collection}/{alices['id']}", headers=alice).json() == alices


def test_boris_cannot_open_an_account_at_alices_institution(
    client: TestClient, boris: dict[str, str], alices_bank: dict[str, object]
) -> None:
    body = {**DEPOSIT, "institution_id": alices_bank["id"]}

    response = client.post(ACCOUNTS, json=body, headers=boris)

    assert response.status_code == 404
    assert client.get(ACCOUNTS, headers=boris).json() == []


def test_boris_cannot_move_his_account_to_alices_institution(
    client: TestClient, boris: dict[str, str], alices_bank: dict[str, object]
) -> None:
    boriss = created(client.post(ACCOUNTS, json=PENSION, headers=boris))

    response = client.patch(
        f"{ACCOUNTS}/{boriss['id']}",
        json={"institution_id": alices_bank["id"]},
        headers=boris,
    )

    assert response.status_code == 404
    assert client.get(f"{ACCOUNTS}/{boriss['id']}", headers=boris).json() == boriss


def test_each_list_holds_only_its_callers_records(
    client: TestClient,
    alice: dict[str, str],
    boris: dict[str, str],
    alices_bank: dict[str, object],
    alices_deposit: dict[str, object],
    alices_share: dict[str, object],
) -> None:
    boriss_bank = created(client.post(INSTITUTIONS, json=BANK_A, headers=boris))
    boriss_pension = created(client.post(ACCOUNTS, json=PENSION, headers=boris))
    boriss_share = created(client.post(ASSETS, json=SHARE, headers=boris))
    alices_lari = client.get(ASSETS, params={"class": "fiat"}, headers=alice).json()

    lists = {
        owner: (
            client.get(INSTITUTIONS, headers=headers).json(),
            client.get(ACCOUNTS, headers=headers).json(),
            client.get(ASSETS, headers=headers).json(),
        )
        for owner, headers in (("alice", alice), ("boris", boris))
    }

    assert [asset["fiat_code"] for asset in alices_lari] == ["GEL"]
    assert lists == {
        "alice": ([alices_bank], [alices_deposit], [*alices_lari, alices_share]),
        "boris": ([boriss_bank], [boriss_pension], [boriss_share]),
    }


def test_an_identifier_of_alices_never_conflicts_with_boriss(
    client: TestClient,
    alice: dict[str, str],
    boris: dict[str, str],
    alices_share: dict[str, object],
) -> None:
    """A 409 would also leak the ID of Alice's asset to Boris."""
    boriss_share = created(client.post(ASSETS, json=SHARE, headers=boris))

    found = client.get(
        ASSETS, params={"identifier": "XS0000000017"}, headers=boris
    ).json()

    assert boriss_share["id"] != alices_share["id"]
    assert found == [boriss_share]
    assert client.get(ASSETS, headers=alice).json() == [alices_share]


def test_the_same_name_in_two_catalogs_makes_two_independent_records(
    client: TestClient,
    alice: dict[str, str],
    boris: dict[str, str],
    alices_bank: dict[str, object],
) -> None:
    boriss_bank = created(client.post(INSTITUTIONS, json=BANK_A, headers=boris))

    client.patch(
        f"{INSTITUTIONS}/{boriss_bank['id']}", json={"country": "CA"}, headers=boris
    )

    assert boriss_bank["id"] != alices_bank["id"]
    assert client.get(f"{INSTITUTIONS}/{alices_bank['id']}", headers=alice).json() == (
        alices_bank
    )


@pytest.fixture
def alice_id(client: TestClient, alice: dict[str, str]) -> str:
    owner_id: str = client.get("/api/v1/auth/me", headers=alice).json()["id"]
    return owner_id


def refused_owner_override(response: httpx2.Response) -> bool:
    return response.status_code == 422 and response.json()["error"]["fields"] == [
        {"path": "owner_id", "reason": "owner_override_forbidden"}
    ]


@pytest.mark.parametrize("path", [INSTITUTIONS, ACCOUNTS, ASSETS])
def test_boris_cannot_list_alices_records_by_naming_her(
    client: TestClient,
    alices_deposit: dict[str, object],
    alices_share: dict[str, object],
    boris: dict[str, str],
    alice_id: str,
    path: str,
) -> None:
    response = client.get(path, params={"owner_id": alice_id}, headers=boris)

    assert refused_owner_override(response)


@pytest.mark.parametrize(
    ("path", "body"),
    [(INSTITUTIONS, BANK_A), (ACCOUNTS, PENSION), (ASSETS, SHARE)],
    ids=["institution", "account", "asset"],
)
def test_boris_cannot_add_a_record_to_alices_catalog_by_naming_her(
    client: TestClient,
    alice: dict[str, str],
    boris: dict[str, str],
    alice_id: str,
    path: str,
    body: dict[str, object],
) -> None:
    response = client.post(path, json={**body, "owner_id": alice_id}, headers=boris)

    assert refused_owner_override(response)
    assert client.get(path, headers=alice).json() == []
    assert client.get(path, headers=boris).json() == []


type Json = dict[str, Any]


@dataclass(frozen=True, slots=True)
class Ledger:
    """One owner's current account in lari, funded from an opening, and the shares
    it bought: one lot."""

    headers: dict[str, str]
    current: str
    gel: str
    share: str
    opening: str
    buy: str
    lot: str


def open_ledger(client: TestClient, headers: dict[str, str]) -> Ledger:
    def post(path: str, body: Json) -> Json:
        posted: Json = created(client.post(path, json=body, headers=headers))
        return posted

    bank = post(INSTITUTIONS, BANK_A)
    current = post(
        ACCOUNTS,
        {
            "kind": "bank",
            "label": "Current",
            "tracking_mode": "ledger",
            "institution_id": bank["id"],
            "currencies": ["GEL"],
        },
    )["id"]
    gel = client.get(ASSETS, params={"identifier": "GEL"}, headers=headers).json()
    share = post(ASSETS, SHARE)["id"]
    opening = post(
        SNAPSHOTS,
        {
            "account_id": current,
            "asset_id": gel[0]["id"],
            "observed_on": "2026-09-30",
            "quantity": "1000",
            "purpose": "opening",
            "source": "Bank A statement for September",
        },
    )["id"]
    buy = post(
        OPERATIONS,
        {
            "type": "buy",
            "custody_account_id": current,
            "asset_id": share,
            "units": "10",
            "cash_account_id": current,
            "trade_amount": "400",
            "trade_currency": "GEL",
            "trade_on": "2026-10-01",
        },
    )
    [lot] = [lot["lot_id"] for leg in buy["movements"] for lot in leg["lots"]]
    return Ledger(headers, current, gel[0]["id"], share, opening, buy["id"], lot)


@pytest.fixture
def alices_ledger(client: TestClient, alice: dict[str, str]) -> Ledger:
    return open_ledger(client, alice)


@pytest.fixture
def boriss_ledger(client: TestClient, boris: dict[str, str]) -> Ledger:
    return open_ledger(client, boris)


def holdings(client: TestClient, ledger: Ledger) -> dict[tuple[str, str], Decimal]:
    """Each account and asset's quantity at the end of 31 October."""
    response = client.get(POSITIONS, params={"as_of": AS_OF}, headers=ledger.headers)
    assert response.status_code == 200, response.text
    return {
        (position["holder"]["account_id"], position["asset_id"]): Decimal(
            position["quantity"]
        )
        for position in response.json()["positions"]
    }


def operation_ids(client: TestClient, ledger: Ledger) -> list[str]:
    listed = client.get(OPERATIONS, headers=ledger.headers).json()
    return [operation["id"] for operation in listed["items"]]


def deposit(ledger: Ledger) -> Json:
    return {
        "type": "cash_in",
        "account_id": ledger.current,
        "asset_id": ledger.gel,
        "quantity": "50",
        "booked_on": "2026-10-02",
    }


def test_the_same_command_key_from_alice_and_boris_posts_two_operations(
    client: TestClient, alices_ledger: Ledger, boriss_ledger: Ledger
) -> None:
    replies = [
        client.post(
            OPERATIONS,
            json=deposit(ledger),
            headers={**ledger.headers, "Idempotency-Key": "deposit-1"},
        )
        for ledger in (alices_ledger, boriss_ledger)
    ]

    alices, boriss = (created(reply)["id"] for reply in replies)
    assert [reply.headers.get("Idempotent-Replayed") for reply in replies] == [
        None,
        None,
    ]
    assert alices != boriss
    assert operation_ids(client, alices_ledger)[-1] == alices
    assert operation_ids(client, boriss_ledger)[-1] == boriss


def test_boris_gets_for_alices_operation_the_404_of_one_that_does_not_exist(
    client: TestClient, alices_ledger: Ledger, boriss_ledger: Ledger
) -> None:
    correction = {"expected_revision": 1, "reason": "Mine now", "void": True}

    for operation_id in (alices_ledger.buy, str(new_id())):
        found = client.get(
            f"{OPERATIONS}/{operation_id}", headers=boriss_ledger.headers
        )
        corrected = client.post(
            f"{OPERATIONS}/{operation_id}/corrections",
            json=correction,
            headers=boriss_ledger.headers,
        )

        assert (found.status_code, corrected.status_code) == (404, 404)
        assert found.json() == corrected.json()
    alices_buy = client.get(
        f"{OPERATIONS}/{alices_ledger.buy}", headers=alices_ledger.headers
    ).json()
    assert alices_buy["status"] == "active"


def test_each_ledger_query_holds_only_its_callers_records(
    client: TestClient, alices_ledger: Ledger, boriss_ledger: Ledger
) -> None:
    def query(ledger: Ledger, path: str, **params: str) -> Any:
        response = client.get(path, params=params, headers=ledger.headers)
        assert response.status_code == 200, response.text
        return response.json()

    def everything(ledger: Ledger) -> tuple[Any, ...]:
        return (
            [operation["id"] for operation in query(ledger, OPERATIONS)["items"]],
            [snapshot["id"] for snapshot in query(ledger, SNAPSHOTS)],
            {
                position["holder"]["account_id"]
                for position in query(ledger, POSITIONS, as_of=AS_OF)["positions"]
            },
            [
                item["lot"]["id"]
                for item in query(ledger, LOTS, as_of=AS_OF, asset_id=ledger.share)[
                    "items"
                ]
            ],
            query(ledger, SUMMARY, as_of=AS_OF, currency="GEL")["known_total"],
        )

    def through_alices_ids(ledger: Ledger) -> tuple[Any, ...]:
        return (
            query(ledger, OPERATIONS, account_id=alices_ledger.current)["items"],
            query(ledger, OPERATIONS, lot_id=alices_ledger.lot)["items"],
            query(ledger, SNAPSHOTS, account_id=alices_ledger.current),
            query(ledger, POSITIONS, as_of=AS_OF, account_id=alices_ledger.current)[
                "positions"
            ],
            query(ledger, LOTS, as_of=AS_OF, asset_id=alices_ledger.share)["items"],
            query(ledger, QUOTES, asset_id=alices_ledger.share),
        )

    assert everything(alices_ledger) == (
        [alices_ledger.buy],
        [alices_ledger.opening],
        {alices_ledger.current},
        [alices_ledger.lot],
        "600.00",
    )
    assert everything(boriss_ledger) == (
        [boriss_ledger.buy],
        [boriss_ledger.opening],
        {boriss_ledger.current},
        [boriss_ledger.lot],
        "600.00",
    )
    assert through_alices_ids(boriss_ledger) == ([], [], [], [], [], [])


# Boris's commands that name one of Alice's records, each where it can stand.
ALICES_REFERENCES: dict[str, tuple[str, Callable[[Ledger, Ledger], Json]]] = {
    "transfer-from-her-account": (
        OPERATIONS,
        lambda alices, boriss: {
            "type": "transfer",
            "from_account_id": alices.current,
            "to_account_id": boriss.current,
            "asset_id": boriss.gel,
            "quantity": "100",
            "sent_on": "2026-10-02",
            "received_on": "2026-10-02",
        },
    ),
    "transfer-to-her-account": (
        OPERATIONS,
        lambda alices, boriss: {
            "type": "transfer",
            "from_account_id": boriss.current,
            "to_account_id": alices.current,
            "asset_id": boriss.gel,
            "quantity": "100",
            "sent_on": "2026-10-02",
            "received_on": "2026-10-02",
        },
    ),
    "her-asset": (
        OPERATIONS,
        lambda alices, boriss: {**deposit(boriss), "asset_id": alices.gel},
    ),
    "her-lot": (
        OPERATIONS,
        lambda alices, boriss: {
            "type": "sell",
            "custody_account_id": boriss.current,
            "asset_id": boriss.share,
            "units": "4",
            "cash_account_id": boriss.current,
            "proceeds": "200",
            "currency": "GEL",
            "trade_on": "2026-10-02",
            "lots": [{"lot_id": alices.lot, "quantity": "4"}],
        },
    ),
    "her-asset-as-related": (
        OPERATIONS,
        lambda alices, boriss: {
            "type": "dividend",
            "account_id": boriss.current,
            "asset_id": boriss.gel,
            "net_amount": "5",
            "booked_on": "2026-10-02",
            "related_asset_id": alices.share,
        },
    ),
    "her-operation-as-related": (
        OPERATIONS,
        lambda alices, boriss: {
            "type": "fee",
            "account_id": boriss.current,
            "asset_id": boriss.gel,
            "amount": "1",
            "booked_on": "2026-10-02",
            "related_operation_id": alices.buy,
        },
    ),
    "snapshot-of-her-account": (
        SNAPSHOTS,
        lambda alices, boriss: {
            "account_id": alices.current,
            "asset_id": boriss.gel,
            "observed_on": "2026-10-31",
            "quantity": "0",
            "purpose": "statement",
            "source": "Bank A statement for October",
        },
    ),
    "correction-of-her-snapshot": (
        SNAPSHOTS,
        lambda alices, boriss: {
            "account_id": boriss.current,
            "asset_id": boriss.gel,
            "observed_on": "2026-09-30",
            "quantity": "0",
            "purpose": "opening",
            "source": "Bank A statement for September",
            "supersedes_id": alices.opening,
            "reason": "Mine now",
        },
    ),
    "quote-of-her-share": (
        QUOTES,
        lambda alices, boriss: {
            "asset_id": alices.share,
            "quote_currency": "GEL",
            "quoted_on": "2026-10-31",
            "price": "50",
            "source": "Exchange close",
        },
    ),
}


@pytest.mark.parametrize("reference", ALICES_REFERENCES)
def test_a_command_of_boris_naming_alices_record_gets_404_and_changes_neither_ledger(
    client: TestClient,
    alices_ledger: Ledger,
    boriss_ledger: Ledger,
    reference: str,
) -> None:
    path, body = ALICES_REFERENCES[reference]
    before = {
        ledger.current: (holdings(client, ledger), operation_ids(client, ledger))
        for ledger in (alices_ledger, boriss_ledger)
    }

    response = client.post(
        path, json=body(alices_ledger, boriss_ledger), headers=boriss_ledger.headers
    )

    assert response.status_code == 404, response.text
    assert response.json()["error"]["reason"] == "not_found"
    assert {
        ledger.current: (holdings(client, ledger), operation_ids(client, ledger))
        for ledger in (alices_ledger, boriss_ledger)
    } == before


@pytest.mark.parametrize(
    ("path", "params"),
    [
        (OPERATIONS, {}),
        (POSITIONS, {"as_of": AS_OF}),
        (LOTS, {"as_of": AS_OF}),
        (SUMMARY, {"as_of": AS_OF}),
    ],
    ids=["operations", "positions", "lots", "summary"],
)
def test_boris_cannot_query_alices_ledger_by_naming_her(
    client: TestClient,
    alices_ledger: Ledger,
    boriss_ledger: Ledger,
    alice_id: str,
    path: str,
    params: dict[str, str],
) -> None:
    query = {**params, "owner_id": alice_id}
    if path == LOTS:
        query["asset_id"] = alices_ledger.share

    response = client.get(path, params=query, headers=boriss_ledger.headers)

    assert refused_owner_override(response)


def test_boris_cannot_post_to_alices_ledger_by_naming_her(
    client: TestClient,
    alices_ledger: Ledger,
    boriss_ledger: Ledger,
    alice_id: str,
) -> None:
    body = {**deposit(boriss_ledger), "owner_id": alice_id}

    response = client.post(OPERATIONS, json=body, headers=boriss_ledger.headers)

    assert refused_owner_override(response)
    assert operation_ids(client, alices_ledger) == [alices_ledger.buy]
    assert operation_ids(client, boriss_ledger) == [boriss_ledger.buy]


def upload(
    client: TestClient, headers: dict[str, str], key: str = "statement-1"
) -> str:
    response = client.post(
        IMPORTS,
        files={"file": ("statement.csv", STATEMENT, "text/csv")},
        headers={**headers, "Idempotency-Key": key},
    )
    assert response.status_code == 202, response.text
    import_id: str = response.json()["import_id"]
    return import_id


def owner_of(client: TestClient, headers: dict[str, str]) -> OwnerId:
    return OwnerId(UUID(client.get(ME, headers=headers).json()["id"]))


async def test_identical_bytes_and_keys_from_alice_and_boris_make_independent_imports(
    client: TestClient,
    alice: dict[str, str],
    boris: dict[str, str],
    owner_storage: OwnerStorage,
) -> None:
    alices = upload(client, alice)

    boriss = upload(client, boris)

    assert alices != boriss
    for headers, own in ((alice, alices), (boris, boriss)):
        listed = client.get(IMPORTS, headers=headers).json()["items"]
        original = client.get(f"{IMPORTS}/{own}/file", headers=headers)
        assert ([found["id"] for found in listed], original.content) == (
            [own],
            STATEMENT,
        )
    alice_id, boris_id = owner_of(client, alice), owner_of(client, boris)
    alices_files, boriss_files = (
        await owner_storage.files(alice_id),
        await owner_storage.files(boris_id),
    )
    assert len(alices_files) == len(boriss_files) == 1
    assert set(alices_files).isdisjoint(boriss_files)
    alices_objects = [found.key for found in await owner_storage.objects(alice_id)]
    boriss_objects = [found.key for found in await owner_storage.objects(boris_id)]
    assert len(alices_objects) == len(boriss_objects) == 1
    assert alices_objects != boriss_objects


def test_boris_gets_for_alices_import_and_original_the_404_of_a_missing_one(
    client: TestClient, alice: dict[str, str], boris: dict[str, str]
) -> None:
    alices = upload(client, alice)
    missing = new_id()

    for path in ("{}", "{}/file"):
        foreign = client.get(f"{IMPORTS}/{path.format(alices)}", headers=boris)
        absent = client.get(f"{IMPORTS}/{path.format(missing)}", headers=boris)

        assert (foreign.status_code, foreign.json()) == (
            absent.status_code,
            absent.json(),
        )
        assert foreign.status_code == 404


def test_boris_cannot_upload_into_alices_files_by_naming_her(
    client: TestClient, alice: dict[str, str], boris: dict[str, str], alice_id: str
) -> None:
    response = client.post(
        IMPORTS,
        files={"file": ("statement.csv", STATEMENT)},
        data={"owner_id": alice_id},
        headers=boris,
    )

    assert refused_owner_override(response)
    assert client.get(IMPORTS, headers=alice).json()["items"] == []
    assert client.get(IMPORTS, headers=boris).json()["items"] == []


def statement_accounts(client: TestClient, headers: dict[str, str]) -> dict[str, str]:
    """The accounts the A08 statements name, by their refs."""
    bank = created(client.post(INSTITUTIONS, json=BANK_A, headers=headers))
    body = {
        "kind": "bank",
        "tracking_mode": "ledger",
        "institution_id": bank["id"],
        "currencies": ["GEL"],
        "allow_negative": True,
    }
    return {
        ref: str(
            created(
                client.post(ACCOUNTS, json={**body, "label": ref}, headers=headers)
            )["id"]
        )
        for ref in ("acc-4321", "acc-8765", "acc-9876")
    }


def posted(client: TestClient, headers: dict[str, str], operation: Json) -> str:
    return str(created(client.post(OPERATIONS, json=operation, headers=headers))["id"])


@pytest.mark.usefixtures("empty_queue")
async def test_boriss_import_is_never_offered_alices_records(
    client: TestClient,
    alice: dict[str, str],
    boris: dict[str, str],
    identity_provider: IdentityProvider,
    api_uow: UnitOfWork,
) -> None:
    """Alice's ledger holds what every rule would find for the statement: records
    committed from the same bytes, external IDs, a pending transfer and the same
    amounts. Boris imports those bytes, also with her accounts suggested."""
    extractor = ControlledExtractor(client, identity_provider.service_token())
    alices, boriss = (
        statement_accounts(client, alice),
        statement_accounts(client, boris),
    )
    alice_id = owner_of(client, alice)
    first = extract(client, extractor, alice, "a08_statement", alices)
    gel = client.get(ASSETS, params={"identifier": "GEL"}, headers=alice).json()[0]
    spend = {"type": "cash_out", "asset_id": gel["id"], "booked_on": "2026-11-03"}
    coffees = [
        posted(
            client,
            alice,
            {**spend, "account_id": alices["acc-4321"], "quantity": "12"},
        )
        for _ in range(2)
    ]
    transfer = {
        "type": "transfer",
        "from_account_id": alices["acc-4321"],
        "asset_id": gel["id"],
    }
    done = posted(
        client,
        alice,
        {
            **transfer,
            "to_account_id": alices["acc-8765"],
            "quantity": "300",
            "sent_on": "2026-11-10",
            "received_on": "2026-11-10",
        },
    )
    pending = posted(
        client,
        alice,
        {
            **transfer,
            "to_account_id": alices["acc-9876"],
            "quantity": "500",
            "sent_on": "2026-11-12",
        },
    )
    await commit_by_hand(
        api_uow, alice_id, first, {1: coffees[0], 2: coffees[1], 3: done, 4: done}
    )
    await record_source(api_uow, alice_id, pending, alices["acc-4321"], "OUT-55")
    alices_records = {*coffees, done, pending}

    again = extract(client, extractor, alice, "a08_statement", alices)
    receipt = extract(client, extractor, alice, "a08_receiving", alices)
    boris_id = owner_of(client, boris)
    foreign = [
        extract(client, extractor, boris, fixture, suggested)
        for fixture, suggested in (
            ("a08_statement", boriss),
            ("a08_receiving", boriss),
            ("a08_overlap", boriss),
            ("a08_statement", alices),
        )
    ]

    # The same statements offer Alice her records, so Boris's have them to miss.
    offered = [
        draft.targets()
        for job in (again, receipt)
        for draft in (await drafts(api_uow, alice_id, job)).values()
    ]
    assert set[str]().union(*offered) == alices_records
    for job in foreign:
        found = await drafts(api_uow, boris_id, job)
        assert set[str]().union(*(draft.targets() for draft in found.values())) == set()
    create = Draft([], {"decision": "create"})
    assert await drafts(api_uow, boris_id, foreign[0]) == {
        1: create,
        2: create,
        3: Draft([], {"decision": "create", "with_item_id": 4}),
        4: Draft([], {"decision": "create", "with_item_id": 3}),
    }
    # A lone incoming transfer: nothing of Boris's is waiting for it.
    assert await drafts(api_uow, boris_id, foreign[1]) == {1: Draft([], None)}


@pytest.fixture
def extractor(
    client: TestClient, identity_provider: IdentityProvider
) -> ControlledExtractor:
    return ControlledExtractor(client, identity_provider.service_token())


@pytest.mark.usefixtures("empty_queue")
def test_the_results_of_identical_bytes_hold_only_their_owners_items_and_accounts(
    client: TestClient,
    alice: dict[str, str],
    boris: dict[str, str],
    extractor: ControlledExtractor,
) -> None:
    accounts = {
        name: statement_accounts(client, headers)
        for name, headers in (("alice", alice), ("boris", boris))
    }
    jobs = {
        name: extract(client, extractor, headers, "a08_statement", accounts[name])
        for name, headers in (("alice", alice), ("boris", boris))
    }

    results = {
        name: items_of(client, headers, jobs[name])
        for name, headers in (("alice", alice), ("boris", boris))
    }

    for name, items in results.items():
        assert [item["seq"] for item in items] == [1, 2, 3, 4], name
        assert {item["account"]["account_id"] for item in items} == {
            accounts[name]["acc-4321"],
            accounts[name]["acc-8765"],
        }, name
    ids = {name: {item["id"] for item in items} for name, items in results.items()}
    assert ids["alice"].isdisjoint(ids["boris"])


@pytest.mark.usefixtures("empty_queue")
def test_identical_bytes_and_command_keys_commit_independently(
    client: TestClient,
    alice: dict[str, str],
    boris: dict[str, str],
    extractor: ControlledExtractor,
) -> None:
    jobs = {
        name: extract(
            client,
            extractor,
            headers,
            "a08_statement",
            statement_accounts(client, headers),
        )
        for name, headers in (("alice", alice), ("boris", boris))
    }

    results = {
        name: send_commit(client, headers, jobs[name], key="commit-1")
        for name, headers in (("alice", alice), ("boris", boris))
    }

    posted: dict[str, list[str]] = {}
    for name, headers in (("alice", alice), ("boris", boris)):
        assert results[name].status_code == 200, results[name].text
        assert "Idempotent-Replayed" not in results[name].headers
        posted[name] = results[name].json()["operation_ids"]
        listed = client.get(OPERATIONS, headers=headers).json()["items"]
        assert sorted(found["id"] for found in listed) == sorted(posted[name])
        for operation_id in posted[name]:
            found = client.get(f"{OPERATIONS}/{operation_id}", headers=headers).json()
            assert {each["import_id"] for each in found["evidence"]} == {jobs[name]}
    assert len(posted["alice"]) == len(posted["boris"]) == 3
    assert set(posted["alice"]).isdisjoint(posted["boris"])


@pytest.mark.usefixtures("empty_queue")
def test_boris_gets_for_alices_commit_the_404_of_a_missing_import(
    client: TestClient,
    alice: dict[str, str],
    boris: dict[str, str],
    extractor: ControlledExtractor,
) -> None:
    accounts = statement_accounts(client, alice)
    alices = extract(client, extractor, alice, "a08_statement", accounts)
    body = {"expected_revision": 1}

    foreign = client.post(f"{IMPORTS}/{alices}/commit", json=body, headers=boris)
    missing = client.post(f"{IMPORTS}/{new_id()}/commit", json=body, headers=boris)
    naming_her = client.post(
        f"{IMPORTS}/{alices}/commit",
        json={**body, "owner_id": str(owner_of(client, alice))},
        headers=boris,
    )

    assert (foreign.status_code, foreign.json()) == (404, missing.json())
    assert refused_owner_override(naming_her)
    assert client.get(f"{IMPORTS}/{alices}", headers=alice).json()["stage"] == "review"
    assert client.get(OPERATIONS, headers=alice).json()["items"] == []


@pytest.mark.usefixtures("empty_queue")
def test_boris_cannot_link_his_item_to_alices_operation(
    client: TestClient,
    alice: dict[str, str],
    boris: dict[str, str],
    extractor: ControlledExtractor,
) -> None:
    alices = extract(
        client, extractor, alice, "a08_statement", statement_accounts(client, alice)
    )
    [coffee, *_] = committed(client, alice, alices)["operation_ids"]
    boriss = extract(
        client, extractor, boris, "a08_statement", statement_accounts(client, boris)
    )
    [first, *_] = client.get(f"{IMPORTS}/{boriss}/items", headers=boris).json()["items"]

    refused = client.patch(
        f"{IMPORTS}/{boriss}/items/{first['id']}",
        json={"decision": "link", "target_id": coffee},
        headers=boris,
    )
    result = committed(client, boris, boriss)

    assert refused.status_code == 404
    assert (result["created"], result["linked"]) == (4, 0)
    evidence = client.get(f"{OPERATIONS}/{coffee}", headers=alice).json()["evidence"]
    assert {each["import_id"] for each in evidence} == {alices}

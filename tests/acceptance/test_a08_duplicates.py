"""A08 (spec §8): duplicates and the receiving leg of a transfer.

Covers what each draft item is offered before commit, and what its commit posts: an
exact re-upload, an overlapping statement, the receiving statement of a pending
transfer, a repeated commit, and two genuine entries of the same amount on one day.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient

from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from support.controlled_extractor import ControlledExtractor, recorded
from support.drafts import (
    Draft,
    commit_by_hand,
    committed,
    drafts,
    extract,
    record_source,
    send_commit,
)

if TYPE_CHECKING:
    from conftest import IdentityProvider

pytestmark = pytest.mark.usefixtures("empty_queue")

ACCOUNTS = "/api/v1/accounts"
INSTITUTIONS = "/api/v1/institutions"
ASSETS = "/api/v1/assets"
OPERATIONS = "/api/v1/operations"
ME = "/api/v1/auth/me"

type Json = dict[str, Any]


def created(response: httpx2.Response) -> str:
    assert response.status_code == 201, response.text
    record_id: str = response.json()["id"]
    return record_id


@dataclass(frozen=True, slots=True)
class Owner:
    """An owner with a current and a savings account at Bank A, and one at Bank B."""

    client: TestClient
    headers: dict[str, str]
    owner_id: OwnerId
    current: str
    savings: str
    other_bank: str
    gel: str

    @property
    def refs(self) -> dict[str, str]:
        """The accounts as the statements name them."""
        return {
            "acc-4321": self.current,
            "acc-8765": self.savings,
            "acc-9876": self.other_bank,
        }

    def post(self, operation: Json) -> str:
        return created(
            self.client.post(OPERATIONS, json=operation, headers=self.headers)
        )

    def operations(self, kind: str) -> list[Json]:
        """Every operation of the type, each with its evidence."""
        listed = self.client.get(
            OPERATIONS, params={"type": kind}, headers=self.headers
        )
        assert listed.status_code == 200, listed.text
        return [self.operation(found["id"]) for found in listed.json()["items"]]

    def operation(self, operation_id: str) -> Json:
        response = self.client.get(f"{OPERATIONS}/{operation_id}", headers=self.headers)
        assert response.status_code == 200, response.text
        found: Json = response.json()
        return found

    def spend(self, quantity: str, on: str) -> str:
        return self.post(
            {
                "type": "cash_out",
                "account_id": self.current,
                "asset_id": self.gel,
                "quantity": quantity,
                "booked_on": on,
            }
        )

    def send(
        self, to: str, quantity: str, on: str, received_on: str | None = None
    ) -> str:
        return self.post(
            {
                "type": "transfer",
                "from_account_id": self.current,
                "to_account_id": to,
                "asset_id": self.gel,
                "quantity": quantity,
                "sent_on": on,
                "received_on": received_on,
            }
        )


@pytest.fixture
def alice(client: TestClient, identity_provider: IdentityProvider) -> Owner:
    headers = identity_provider.bearer("alice")

    def account(label: str, bank: str) -> str:
        institution = created(
            client.post(
                INSTITUTIONS,
                json={"name": bank, "type": "bank", "country": "GE"},
                headers=headers,
            )
        )
        body = {
            "kind": "bank",
            "label": label,
            "tracking_mode": "ledger",
            "institution_id": institution,
            "currencies": ["GEL"],
            "allow_negative": True,
        }
        return created(client.post(ACCOUNTS, json=body, headers=headers))

    current = account("Current", "Bank A")
    savings = account("Savings", "Bank A")
    other_bank = account("Abroad", "Bank B")
    [gel] = client.get(ASSETS, params={"identifier": "GEL"}, headers=headers).json()
    owner_id = OwnerId(UUID(client.get(ME, headers=headers).json()["id"]))
    return Owner(
        client, headers, owner_id, current, savings, other_bank, str(gel["id"])
    )


@pytest.fixture
def extractor(
    client: TestClient, identity_provider: IdentityProvider
) -> ControlledExtractor:
    return ControlledExtractor(client, identity_provider.service_token())


async def imported(
    uow: UnitOfWork, extractor: ControlledExtractor, owner: Owner, fixture: str
) -> tuple[str, dict[int, Draft]]:
    import_id = extract(
        owner.client, extractor, owner.headers, fixture, suggested=owner.refs
    )
    return import_id, await drafts(uow, owner.owner_id, import_id)


def linked(target: str, rule: str) -> Draft:
    return Draft([offered(target, rule)], {"decision": "link", "target_id": target})


def offered(target: str, rule: str) -> Json:
    return {"rule": rule, "target_kind": "operation", "target_id": target}


CREATE = Draft([], {"decision": "create"})


@pytest.mark.parametrize(
    "fixture", ["a08_statement", "a08_overlap", "a08_sending", "a08_receiving"]
)
def test_the_recordings_state_each_amount_with_the_sign_its_row_shows(
    fixture: str,
) -> None:
    """As an extractor sends a spreadsheet's amounts
    (docs/extractor-requirements.md#columns-and-stored-cell-values)."""
    for item in recorded(fixture, "chunk-1")["items"]:
        assert item["amount"] in item["evidence"][0]["excerpt"].split(" | ")


async def test_a_first_import_keeps_two_genuine_entries_apart_and_joins_the_transfer(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    _, found = await imported(api_uow, extractor, alice, "a08_statement")

    assert found == {
        1: CREATE,
        2: CREATE,
        3: Draft([], {"decision": "create", "with_item_id": 4}),
        4: Draft([], {"decision": "create", "with_item_id": 3}),
    }


async def test_the_same_file_again_links_each_row_to_what_was_committed_from_it(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    first, _ = await imported(api_uow, extractor, alice, "a08_statement")
    coffee, second_coffee = (
        alice.spend("12", "2026-11-03"),
        alice.spend("12", "2026-11-03"),
    )
    transfer = alice.send(alice.savings, "300", "2026-11-10", "2026-11-10")
    await commit_by_hand(
        api_uow,
        alice.owner_id,
        first,
        {1: coffee, 2: second_coffee, 3: transfer, 4: transfer},
    )

    _, found = await imported(api_uow, extractor, alice, "a08_statement")

    assert {seq: draft.proposal for seq, draft in found.items()} == {
        1: {"decision": "link", "target_id": coffee},
        2: {"decision": "link", "target_id": second_coffee},
        3: {"decision": "link", "target_id": transfer, "with_item_id": 4},
        4: {"decision": "link", "target_id": transfer, "with_item_id": 3},
    }
    assert found[1].candidates == [offered(coffee, "reupload")]
    assert found[3].candidates == [offered(transfer, "reupload")]
    assert found[4].candidates == [offered(transfer, "reupload")]


async def test_an_overlapping_statement_offers_what_is_recorded_and_no_more(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    """The second statement repeats one coffee and the transfer by their IDs, adds
    another coffee of the same amount on the same day, and a card payment that was
    entered by hand, with no ID."""
    coffee, second_coffee = (
        alice.spend("12", "2026-11-03"),
        alice.spend("12", "2026-11-03"),
    )
    transfer = alice.send(alice.savings, "300", "2026-11-10", "2026-11-10")
    payment = alice.spend("45.50", "2026-11-11")
    for operation, account, external_id in (
        (coffee, alice.current, "T-101"),
        (second_coffee, alice.current, "T-102"),
        (transfer, alice.current, "TR-7"),
        (transfer, alice.savings, "TR-7"),
    ):
        await record_source(api_uow, alice.owner_id, operation, account, external_id)

    _, found = await imported(api_uow, extractor, alice, "a08_overlap")

    assert found == {
        1: linked(second_coffee, "external_id"),
        2: CREATE,
        3: Draft(
            [offered(transfer, "external_id")],
            {"decision": "link", "target_id": transfer, "with_item_id": 4},
        ),
        4: Draft(
            [offered(transfer, "external_id")],
            {"decision": "link", "target_id": transfer, "with_item_id": 3},
        ),
        5: Draft([offered(payment, "same_amount")], None),
    }


async def test_the_receiving_statement_proposes_the_receipt_of_a_pending_transfer(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    transfer = alice.send(alice.other_bank, "500", "2026-11-12")

    _, found = await imported(api_uow, extractor, alice, "a08_receiving")

    assert found == {
        1: Draft(
            [offered(transfer, "pending_transfer")],
            {
                "decision": "link",
                "target_id": transfer,
                "received_on": "2026-11-14",
                "expected_revision": 1,
            },
        )
    }


def counts(result: Json) -> tuple[int, int, int]:
    return result["created"], result["linked"], result["skipped"]


def sources(operation: Json) -> dict[str, set[str]]:
    """The rows of each import that support the operation."""
    found: dict[str, set[str]] = {}
    for evidence in operation["evidence"]:
        found.setdefault(evidence["import_id"], set()).add(evidence["locator"])
    return found


def imports(extractor: ControlledExtractor, owner: Owner, fixture: str) -> str:
    return extract(
        owner.client, extractor, owner.headers, fixture, suggested=owner.refs
    )


def test_a_file_uploaded_again_after_its_commit_posts_nothing_more(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    first = imports(extractor, alice, "a08_statement")
    assert counts(committed(alice.client, alice.headers, first)) == (4, 0, 0)

    again = imports(extractor, alice, "a08_statement")
    result = committed(alice.client, alice.headers, again)

    assert counts(result) == (0, 4, 0)
    assert result["operation_ids"] == []
    assert len(alice.operations("cash_out")) == 2
    [transfer] = alice.operations("transfer")
    # Both legs' rows, and the headings that name their accounts, from each import.
    assert sources(transfer) == {
        job: {"rows:2", "rows:3", "rows:8", "rows:9"} for job in (first, again)
    }


def test_an_overlapping_statement_posts_only_what_is_new(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    first = imports(extractor, alice, "a08_statement")
    committed(alice.client, alice.headers, first)

    overlap = imports(extractor, alice, "a08_overlap")
    result = committed(alice.client, alice.headers, overlap)

    # T-102 and both legs of TR-7 are recorded. T-103 and the card payment are new.
    assert counts(result) == (2, 3, 0)
    [transfer] = alice.operations("transfer")
    assert set(sources(transfer)) == {first, overlap}
    spent = alice.operations("cash_out")
    assert sorted(found["movements"][0]["quantity"] for found in spent) == [
        "-12.000000000000000000",
        "-12.000000000000000000",
        "-12.000000000000000000",
        "-45.500000000000000000",
    ]


def test_the_receiving_statement_completes_the_transfer_the_other_bank_sent(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    sending = imports(extractor, alice, "a08_sending")
    posted = committed(alice.client, alice.headers, sending)
    assert counts(posted) == (1, 0, 0)

    receiving = imports(extractor, alice, "a08_receiving")
    result = committed(alice.client, alice.headers, receiving)

    assert counts(result) == (0, 1, 0)
    [transfer] = alice.operations("transfer")
    assert [transfer["id"]] == posted["operation_ids"]
    assert [(leg["role"], leg["effective_on"]) for leg in transfer["movements"]] == [
        ("transfer_out", "2026-11-12"),
        ("transit_in", "2026-11-12"),
        ("transit_out", "2026-11-14"),
        ("transfer_in", "2026-11-14"),
    ]
    assert transfer["revision"] == 2
    assert set(sources(transfer)) == {sending, receiving}


def test_a_repeated_commit_adds_no_movement_whatever_its_key(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    job = imports(extractor, alice, "a08_statement")
    first = send_commit(alice.client, alice.headers, job, key="commit-1")
    assert first.status_code == 200, first.text

    repeated = send_commit(alice.client, alice.headers, job, key="commit-1")
    another_key = send_commit(alice.client, alice.headers, job, key="commit-2")
    no_key = send_commit(alice.client, alice.headers, job)

    assert (repeated.status_code, repeated.json()) == (200, first.json())
    assert "Idempotent-Replayed" not in first.headers
    assert repeated.headers["Idempotent-Replayed"] == "true"
    for refused in (another_key, no_key):
        assert refused.status_code == 409
        assert refused.json()["error"]["reason"] == "import_already_committed"
    assert len(alice.operations("cash_out")) == 2
    assert len(alice.operations("transfer")) == 1


def test_two_genuine_entries_of_one_day_stay_two_operations(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    job = imports(extractor, alice, "a08_statement")

    committed(alice.client, alice.headers, job)

    coffees = alice.operations("cash_out")
    assert [
        (leg["quantity"], leg["effective_on"])
        for coffee in coffees
        for leg in coffee["movements"]
    ] == [("-12.000000000000000000", "2026-11-03")] * 2
    rows = [sources(coffee)[job] for coffee in coffees]
    assert sorted(map(sorted, rows)) == [["rows:2", "rows:6"], ["rows:2", "rows:7"]]


def test_a_file_uploaded_twice_before_either_commit_posts_once(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    """The second import was matched while the ledger was empty, so it proposes to
    create what the first has posted since. Its commit is refused once, with the
    proposals brought up to date, and then only links."""
    first, second = (
        imports(extractor, alice, "a08_statement"),
        imports(extractor, alice, "a08_statement"),
    )
    committed(alice.client, alice.headers, first)

    outdated = send_commit(alice.client, alice.headers, second, key="commit")
    result = send_commit(alice.client, alice.headers, second, key="commit")

    assert outdated.status_code == 409
    error = outdated.json()["error"]
    assert error["reason"] == "unresolved_items"
    assert len(error["item_ids"]) == 4
    assert result.status_code == 200, result.text
    assert counts(result.json()) == (0, 4, 0)
    assert len(alice.operations("cash_out")) == 2
    [transfer] = alice.operations("transfer")
    assert set(sources(transfer)) == {first, second}


def test_the_supporting_fragment_opens_from_the_operation(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    """The definition of done (spec §8): commit a reviewed statement, and open its
    supporting fragment from the operation."""
    job = imports(extractor, alice, "a08_statement")
    result = committed(alice.client, alice.headers, job)

    coffee = alice.operation(result["operation_ids"][0])

    [row, heading] = coffee["evidence"]
    assert row == {
        "import_id": job,
        "fields": [
            "kind",
            "type",
            "booked_on",
            "amount",
            "currency",
            "direction",
            "external_id",
        ],
        "excerpt": "03.11.2026 | 4321 | Coffee shop | -12.00 | GEL | T-101",
        "locator": "rows:6",
        "page": None,
        "bbox": None,
        "sheet": None,
        "cell_range": None,
        "row_start": 6,
        "row_end": 6,
        "file_url": f"/api/v1/imports/{job}/file",
    }
    assert heading["locator"] == "rows:2"
    original = alice.client.get(row["file_url"], headers=alice.headers)
    assert original.status_code == 200
    row_no: int = row["row_start"]
    cited = original.text.splitlines()[row_no - 1]
    assert row["excerpt"].split(" | ") == cited.split(",")

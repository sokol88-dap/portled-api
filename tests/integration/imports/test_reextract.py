"""Extracting an import again (docs/import-pipeline.md#re-extraction): who may ask for
it and when, the attempt it starts, and what is left of the owner's review once that
attempt completes. What counts as unchanged is unit tests'
(tests/unit/imports/test_rediff.py)."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.common.clock import FixedClock
from src.common.errors import ImportNotInReview
from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork
from src.imports import commit, drafts, repository, results, service
from src.imports.object_store import OriginalStore
from src.imports.schemas import CommitRequest, ReextractRequest
from src.imports.tables import (
    draft_items,
    import_attempts,
    import_jobs,
    stored_files,
)
from support.controlled_extractor import ControlledExtractor, recorded, statement

if TYPE_CHECKING:
    from conftest import IdentityProvider

pytestmark = pytest.mark.usefixtures("empty_queue")

IMPORTS = "/api/v1/imports"
ACCOUNTS = "/api/v1/accounts"
INSTITUTIONS = "/api/v1/institutions"
OPERATIONS = "/api/v1/operations"
SETTINGS = "/api/v1/settings"
ME = "/api/v1/auth/me"
# Two payments, and both legs of a transfer, in two accounts nobody has mapped yet.
RECORDING = "a08_statement"
COFFEE, SECOND_COFFEE, SENDING, RECEIPT = 1, 2, 3, 4
RACES = 20

type Json = dict[str, Any]
type Recorded = Callable[[Json], None]


def as_recorded(_chunk: Json) -> None:
    """The same results again."""


@dataclass(frozen=True, slots=True)
class Owner:
    client: TestClient
    extractor: ControlledExtractor
    headers: dict[str, str]
    owner_id: OwnerId
    bank: str
    current: str
    savings: str

    def imported(self) -> Import:
        response = self.client.post(
            IMPORTS,
            files={"file": ("statement.csv", statement(RECORDING))},
            headers=self.headers,
        )
        assert response.status_code == 202, response.text
        found = Import(self, response.json()["import_id"])
        found.extract()
        return found

    def allow_cloud_processing(self, *, allowed: bool) -> None:
        response = self.client.patch(
            SETTINGS, json={"allow_cloud_processing": allowed}, headers=self.headers
        )
        assert response.status_code == 200, response.text


@dataclass(frozen=True, slots=True)
class Import:
    """An import, whose items a test names by their ``seq``."""

    owner: Owner
    id: str

    def extract(self, changed: Recorded = as_recorded) -> None:
        """Claim the import and complete it with the recording, ``changed``."""
        extractor = self.owner.extractor
        claimed = extractor.claim()
        assert claimed.status_code == 200, claimed.text
        assert extractor.job_id() == self.id
        chunk = recorded(RECORDING, "chunk-1")
        changed(chunk)
        for number, item in enumerate(chunk["items"], start=1):
            item["item_no"] = number
        saved = extractor.put_chunk(1, chunk)
        assert saved.status_code == 201, saved.text
        completed = extractor.complete(recorded(RECORDING, "complete"))
        assert completed.status_code == 200, completed.text

    def shown(self) -> Json:
        found = self.owner.client.get(
            f"{IMPORTS}/{self.id}", headers=self.owner.headers
        )
        assert found.status_code == 200, found.text
        body: Json = found.json()
        return body

    def items(self, **params: str) -> dict[int, Json]:
        found = self.owner.client.get(
            f"{IMPORTS}/{self.id}/items", params=params, headers=self.owner.headers
        )
        assert found.status_code == 200, found.text
        return {item["seq"]: item for item in found.json()["items"]}

    def change(self, seq: int, **change: object) -> Json:
        response = self.owner.client.patch(
            f"{IMPORTS}/{self.id}/items/{self.items()[seq]['id']}",
            json=change,
            headers=self.owner.headers,
        )
        assert response.status_code == 200, response.text
        body: Json = response.json()
        return body

    def map_accounts(self) -> None:
        self.change(COFFEE, account_id=self.owner.current)
        self.change(RECEIPT, account_id=self.owner.savings)

    def send(self, action: str, revision: int | None = None) -> httpx2.Response:
        """``reextract`` or ``commit``, at the import's current revision."""
        if revision is None:
            revision = self.shown()["revision"]
        return self.owner.client.post(
            f"{IMPORTS}/{self.id}/{action}",
            json={"expected_revision": revision},
            headers=self.owner.headers,
        )

    def requeue(self) -> None:
        response = self.send("reextract")
        assert response.status_code == 202, response.text

    def reextract(self, changed: Recorded = as_recorded) -> None:
        self.requeue()
        self.extract(changed)


def created(response: httpx2.Response) -> str:
    assert response.status_code == 201, response.text
    record_id: str = response.json()["id"]
    return record_id


def refused(response: httpx2.Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["reason"]


def bank_account(client: TestClient, headers: dict[str, str], bank: str) -> str:
    body = {
        "kind": "bank",
        "label": f"Account {new_id()}",
        "tracking_mode": "ledger",
        "institution_id": bank,
        "currencies": ["GEL"],
        "allow_negative": True,
    }
    return created(client.post(ACCOUNTS, json=body, headers=headers))


def owner_named(
    client: TestClient, identity_provider: IdentityProvider, name: str
) -> Owner:
    headers = identity_provider.bearer(name)
    bank = created(
        client.post(
            INSTITUTIONS,
            json={"name": "Bank A", "type": "bank", "country": "GE"},
            headers=headers,
        )
    )
    return Owner(
        client,
        ControlledExtractor(client, identity_provider.service_token()),
        headers,
        OwnerId(UUID(client.get(ME, headers=headers).json()["id"])),
        bank,
        bank_account(client, headers, bank),
        bank_account(client, headers, bank),
    )


@pytest.fixture
def alice(client: TestClient, identity_provider: IdentityProvider) -> Owner:
    return owner_named(client, identity_provider, "alice")


@pytest.fixture
def boris(client: TestClient, identity_provider: IdentityProvider) -> Owner:
    return owner_named(client, identity_provider, "boris")


async def reevaluated(uow: UnitOfWork, found: Import) -> set[UUID]:
    """The items whose stored result a full evaluation of the draft would change."""
    async with uow.owner_transaction(found.owner.owner_id) as session:
        job = await repository.lock_import(session, UUID(found.id))
        assert job is not None
        assert job.attempt_id is not None
        draft = await drafts.read_draft(session, job.attempt_id)
        refs = await drafts.account_refs(session, job.attempt_id)
        reading = await results.reading_of(
            session, job.attempt_id, drafts.mapped_accounts(refs), draft.edits
        )
        changed = await results.recheck(session, reading)
        facts = await results.facts_of(session, reading, draft.item_ids)
        outcomes = await results.matched(
            session, job.file_id, list(facts.values()), draft.decisions
        )
        return changed | await results.store_matches(session, outcomes)


# What is kept.


async def test_after_an_unchanged_re_extraction_every_decision_is_kept(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    found = alice.imported()
    found.map_accounts()
    found.change(
        COFFEE, edits={"amount": "12.50"}, decision="create", with_item_id=None
    )
    found.change(SECOND_COFFEE, decision="skip", reason="Charged twice")
    found.change(SENDING, decision="create")
    before, revision = found.items(), found.shown()["revision"]

    found.reextract()

    after = found.items()
    assert found.shown()["revision"] == revision + 1
    assert {after[seq]["id"] for seq in after}.isdisjoint(
        before[seq]["id"] for seq in before
    )
    ids = {before[seq]["id"]: after[seq]["id"] for seq in before}
    for seq, item in before.items():
        expected = dict(item["decision"])
        if expected["with_item_id"] is not None:
            expected["with_item_id"] = ids[expected["with_item_id"]]
        assert after[seq]["decision"] == expected
        for kept in ("status", "fields", "edits", "account", "issues"):
            assert after[seq][kept] == item[kept], (seq, kept)
        assert after[seq]["changed_since_revision"] is None
    assert after[SENDING]["decision"]["with_item_id"] == after[RECEIPT]["id"]
    assert after[COFFEE]["edits"] == {"amount": "12.50"}
    assert found.items(status="withdrawn") == {}
    assert await reevaluated(api_uow, found) == set()


def test_a_link_and_an_adopted_opening_are_kept(alice: Owner) -> None:
    def with_a_balance(chunk: Json) -> None:
        balance = {
            **chunk["items"][COFFEE - 1],
            "kind": "balance_snapshot",
            "type": None,
            "direction": None,
            "external_id": None,
            "balance_role": "closing",
        }
        chunk["items"].append(balance)

    paid = created(
        alice.client.post(
            OPERATIONS,
            json={
                "type": "cash_out",
                "account_id": alice.current,
                "currency": "GEL",
                "quantity": "12",
                "booked_on": "2026-11-03",
            },
            headers=alice.headers,
        )
    )
    found = alice.imported()
    found.reextract(with_a_balance)
    found.map_accounts()
    found.change(COFFEE, decision="link", target_id=paid)
    found.change(5, decision="create", adopt_as_opening=True)
    before = found.items()

    found.reextract(with_a_balance)

    after = found.items()
    assert after[COFFEE]["decision"] == before[COFFEE]["decision"]
    assert after[COFFEE]["decision"]["target_id"] == paid
    assert after[COFFEE]["proposal"] == before[COFFEE]["proposal"]
    assert after[5]["decision"] == before[5]["decision"]
    assert after[5]["decision"]["adopt_as_opening"] is True


def test_an_account_the_owner_added_is_kept(alice: Owner) -> None:
    """The owner names the other side of a sending, which the document doesn't."""
    found = alice.imported()
    found.map_accounts()
    found.change(
        COFFEE,
        edits={"type": "transfer", "counter_account_id": alice.savings},
        decision="create",
        with_item_id=None,
    )
    # An account that no ref of the document is mapped to gets one of its own.
    third = bank_account(alice.client, alice.headers, alice.bank)
    found.change(SECOND_COFFEE, edits={"counter_account_id": third})
    before = found.items()

    found.reextract()

    after = found.items()
    for seq in (COFFEE, SECOND_COFFEE):
        assert after[seq]["counter_account"] == before[seq]["counter_account"]
        assert after[seq]["edits"] == before[seq]["edits"]
    assert after[SECOND_COFFEE]["counter_account"]["account_id"] == third
    assert after[COFFEE]["decision"] == before[COFFEE]["decision"]


def test_an_unchanged_re_extraction_can_be_committed_once(alice: Owner) -> None:
    found = alice.imported()
    found.map_accounts()
    found.change(SECOND_COFFEE, decision="skip", reason="Charged twice")
    found.reextract()

    committed = found.send("commit")

    assert committed.status_code == 200, committed.text
    body = committed.json()
    assert (body["created"], body["linked"], body["skipped"]) == (3, 0, 1)
    assert len(body["operation_ids"]) == 2
    operation = alice.client.get(
        f"{OPERATIONS}/{body['operation_ids'][0]}", headers=alice.headers
    ).json()
    # One extraction's evidence, not both extractions'.
    excerpts = [each["excerpt"] for each in operation["evidence"]]
    assert len(excerpts) == len(set(excerpts)) == 2


# What goes back to review.


def bigger_coffee(chunk: Json) -> None:
    """The first payment was read wrong."""
    chunk["items"][COFFEE - 1]["amount"] = "-13.00"


async def test_a_changed_item_goes_back_to_review(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    found = alice.imported()
    found.map_accounts()
    found.change(
        COFFEE, edits={"booked_on": "2026-11-04"}, decision="skip", reason="Not mine"
    )
    found.change(SECOND_COFFEE, decision="create")
    revision = found.shown()["revision"]

    found.reextract(bigger_coffee)

    after = found.items()
    changed = after[COFFEE]
    assert (changed["status"], changed["decision"]) == ("pending", None)
    assert changed["changed_since_revision"] == revision
    assert (changed["fields"]["amount"], changed["edits"]) == ("-13.00", {})
    assert after[SECOND_COFFEE]["decision"]["decision"] == "create"
    assert [after[seq]["changed_since_revision"] for seq in (2, 3, 4)] == [None] * 3
    assert found.items(status="pending").keys() == {COFFEE, SENDING, RECEIPT}
    assert await reevaluated(api_uow, found) == set()


def test_a_changed_item_is_never_posted_until_the_owner_decides_it(
    alice: Owner,
) -> None:
    """The owner had skipped it. It has a proposal and no blocking issue, so a commit
    would otherwise create it."""
    found = alice.imported()
    found.map_accounts()
    found.change(COFFEE, decision="skip", reason="Not mine")
    found.reextract(bigger_coffee)
    changed = found.items()[COFFEE]
    assert changed["proposal"]["decision"] == "create"
    assert [each for each in changed["issues"] if each["severity"] == "blocking"] == []

    response = found.send("commit")

    assert refused(response) == (409, "unresolved_items")
    assert response.json()["error"]["item_ids"] == [changed["id"]]
    found.change(COFFEE, decision="skip", reason="Still not mine")
    committed = found.send("commit")
    assert committed.status_code == 200, committed.text
    assert committed.json()["skipped"] == 1


def test_one_changed_leg_clears_the_decision_of_both(alice: Owner) -> None:
    def smaller_receipt(chunk: Json) -> None:
        chunk["items"][RECEIPT - 1]["amount"] = "299.00"

    found = alice.imported()
    found.map_accounts()
    found.change(SENDING, decision="create")
    revision = found.shown()["revision"]

    found.reextract(smaller_receipt)

    after = found.items()
    for seq in (SENDING, RECEIPT):
        assert (after[seq]["status"], after[seq]["decision"]) == ("pending", None)
        assert after[seq]["changed_since_revision"] == revision


def test_a_renumbered_account_keeps_no_mapping_it_was_not_given(alice: Owner) -> None:
    """The document's accounts swap their refs, so the owner's mapping of a ref would
    send each item to the other account."""

    def swapped(chunk: Json) -> None:
        refs = {"acc-4321": "acc-8765", "acc-8765": "acc-4321"}
        for account in chunk["accounts"]:
            account["ref"] = refs[account["ref"]]
        for item in chunk["items"]:
            for name in ("account_ref", "counter_account_ref"):
                if name in item:
                    item[name] = refs[item[name]]

    found = alice.imported()
    found.map_accounts()
    found.change(COFFEE, decision="create")

    found.reextract(swapped)

    coffee = found.items()[COFFEE]
    assert coffee["account"] == {
        "ref": "acc-8765",
        "label": "Current account 4321",
        "account_id": None,
    }
    assert coffee["decision"] is None


def test_an_edit_to_an_account_that_was_not_mapped_yet_is_not_kept(
    alice: Owner,
) -> None:
    """The owner moved the payment to an account of the document, and never said
    which of theirs it is. Now the extractor suggests one."""

    def suggesting_savings(chunk: Json) -> None:
        [savings] = [each for each in chunk["accounts"] if each["ref"] == "acc-8765"]
        savings["suggested_account_id"] = alice.savings

    found = alice.imported()
    found.change(COFFEE, account_id=alice.current)
    found.change(COFFEE, edits={"account_ref": "acc-8765"}, decision="create")
    found.change(SENDING, decision="skip", with_item_id=None, reason="Not mine")
    found.change(SECOND_COFFEE, decision="skip", reason="Not mine")
    revision = found.shown()["revision"]

    found.reextract(suggesting_savings)

    after = found.items()
    # The sending names the same account, as its other side.
    for seq in (COFFEE, SENDING, RECEIPT):
        assert (after[seq]["status"], after[seq]["decision"]) == ("pending", None)
        assert after[seq]["changed_since_revision"] == revision
    assert after[COFFEE]["edits"] == {}
    # Once the other items are decided, nothing posts the payment to the savings.
    for seq in (SENDING, RECEIPT):
        found.change(seq, decision="skip", with_item_id=None, reason="Not mine")
    response = found.send("commit")
    assert refused(response) == (409, "unresolved_items")
    assert response.json()["error"]["item_ids"] == [after[COFFEE]["id"]]


def test_an_item_whose_unmapped_account_is_now_another_goes_back_to_review(
    alice: Owner,
) -> None:
    def another_account(chunk: Json) -> None:
        [account] = [each for each in chunk["accounts"] if each["ref"] == "acc-4321"]
        account.update(label="Card account 5555", number_tail="5555")

    found = alice.imported()
    found.change(COFFEE, decision="skip", reason="4321 is not my account")
    revision = found.shown()["revision"]

    found.reextract(another_account)

    coffee = found.items()[COFFEE]
    assert (coffee["status"], coffee["decision"]) == ("pending", None)
    assert coffee["changed_since_revision"] == revision


# What is missing, and what is new.


def test_a_missing_item_is_withdrawn_and_a_new_one_is_pending(alice: Owner) -> None:
    def another_statement(chunk: Json) -> None:
        added = {
            **chunk["items"][COFFEE - 1],
            "booked_on": "2026-11-04",
            "amount": "-5.00",
            "external_id": "T-103",
            "evidence": [
                {
                    "fields": ["type", "booked_on", "amount", "currency", "direction"],
                    "fragment_refs": ["r4"],
                    "excerpt": "Period | 01.11.2026 | 15.11.2026",
                }
            ],
        }
        chunk["items"][SECOND_COFFEE - 1] = added

    found = alice.imported()
    found.map_accounts()
    for seq in (COFFEE, SECOND_COFFEE):
        found.change(seq, decision="create")
    missing = found.items()[SECOND_COFFEE]

    found.reextract(another_statement)

    new = found.items()[SECOND_COFFEE]
    assert (new["status"], new["changed_since_revision"]) == ("pending", None)
    assert new["fields"]["external_id"] == "T-103"
    [withdrawn] = found.items(status="withdrawn").values()
    assert withdrawn == {**missing, "status": "withdrawn"}
    # It isn't in the draft any more, so nothing changes it and nothing posts it.
    response = alice.client.patch(
        f"{IMPORTS}/{found.id}/items/{withdrawn['id']}",
        json={"decision": "create"},
        headers=alice.headers,
    )
    assert refused(response) == (404, "not_found")
    committed = found.send("commit")
    assert committed.status_code == 200, committed.text
    assert (committed.json()["created"], len(committed.json()["operation_ids"])) == (
        4,
        3,
    )


def listed_twice(chunk: Json) -> None:
    """The first payment's row, read as two payments that nothing tells apart."""
    chunk["items"].insert(COFFEE, dict(chunk["items"][COFFEE - 1]))


def split_in_two(chunk: Json) -> None:
    """The first payment's row, read as a fee and the rest of the payment."""
    whole = chunk["items"][COFFEE - 1]
    fee = {**whole, "type": "fee", "amount": "-1.00", "external_id": None}
    chunk["items"][COFFEE - 1 : COFFEE] = [fee, {**whole, "amount": "-11.00"}]


@pytest.mark.parametrize("read_again", [listed_twice, split_in_two])
def test_every_item_of_a_skipped_row_goes_back_to_review(
    alice: Owner, read_again: Recorded
) -> None:
    """The owner refused the row, so no part of it is posted without their word."""
    found = alice.imported()
    found.map_accounts()
    found.change(COFFEE, decision="skip", reason="Not mine")
    revision = found.shown()["revision"]

    found.reextract(read_again)

    after = found.items()
    first, second = after[1], after[2]
    assert [each["changed_since_revision"] for each in (first, second)] == [
        revision,
        revision,
    ]
    assert after[3]["changed_since_revision"] is None
    for undecided in ([first["id"], second["id"]], [second["id"]]):
        response = found.send("commit")
        assert refused(response) == (409, "unresolved_items")
        assert response.json()["error"]["item_ids"] == undecided
        found.change(3 - len(undecided), decision="skip", reason="Still not mine")
    committed = found.send("commit")
    assert committed.status_code == 200, committed.text
    # The other payment, and both legs of the transfer.
    assert (committed.json()["created"], committed.json()["skipped"]) == (3, 2)


def test_each_re_extraction_is_compared_with_the_one_before(alice: Owner) -> None:
    def without_the_second(chunk: Json) -> None:
        bigger_coffee(chunk)
        del chunk["items"][SECOND_COFFEE - 1]

    found = alice.imported()
    found.map_accounts()
    revision = found.shown()["revision"]
    found.reextract(without_the_second)
    assert len(found.items(status="withdrawn")) == 1

    # Nothing changed since the second extraction, and nobody looked at the coffee.
    found.reextract(without_the_second)

    assert found.items()[COFFEE]["changed_since_revision"] == revision
    assert found.items(status="withdrawn") == {}
    # The second payment is back. An extraction before withdrew an item, so it may be
    # one the owner has decided on.
    revision = found.shown()["revision"]
    found.reextract(bigger_coffee)
    assert found.items()[SECOND_COFFEE]["status"] == "pending"
    assert found.items()[SECOND_COFFEE]["changed_since_revision"] == revision


def test_a_skipped_item_that_is_missing_once_is_not_posted_when_it_is_back(
    alice: Owner,
) -> None:
    """The first payment differs from it throughout: a row that shares its place or
    its facts with another goes back to review anyway."""

    def without_the_second(chunk: Json) -> None:
        bigger_coffee(chunk)
        del chunk["items"][SECOND_COFFEE - 1]

    found = alice.imported()
    found.map_accounts()
    found.reextract(bigger_coffee)
    found.change(COFFEE, decision="create")
    found.change(SECOND_COFFEE, decision="skip", reason="Charged twice")
    found.reextract(without_the_second)
    revision = found.shown()["revision"]

    found.reextract(bigger_coffee)

    after = found.items()
    back = after[SECOND_COFFEE]
    assert (back["status"], back["changed_since_revision"]) == ("pending", revision)
    assert back["proposal"]["decision"] == "create"
    # Only what is back: the others were there all along.
    assert after[COFFEE]["decision"]["decision"] == "create"
    assert [after[seq]["changed_since_revision"] for seq in (3, 4)] == [None, None]
    response = found.send("commit")
    assert refused(response) == (409, "unresolved_items")
    assert response.json()["error"]["item_ids"] == [back["id"]]
    found.change(SECOND_COFFEE, decision="skip", reason="Charged twice")
    committed = found.send("commit")
    assert committed.status_code == 200, committed.text
    assert (committed.json()["created"], committed.json()["skipped"]) == (3, 1)


def test_an_extraction_that_never_completed_is_not_compared_with(
    alice: Owner,
) -> None:
    found = alice.imported()
    found.map_accounts()
    found.change(COFFEE, decision="create")
    found.requeue()
    alice.extractor.claim()
    alice.extractor.release()
    # Another model makes another attempt, which supersedes the open one.
    alice.extractor.model_identifier = "controlled-2"

    found.extract()

    assert found.items()[COFFEE]["decision"]["decision"] == "create"


# The request, and the attempt it starts.


async def test_the_import_waits_in_the_queue_as_if_just_uploaded(
    api_uow: UnitOfWork, alice: Owner, clock: FixedClock
) -> None:
    found = alice.imported()
    revision = found.shown()["revision"]
    async with api_uow.owner_transaction(alice.owner_id) as session:
        await session.execute(
            update(import_jobs)
            .where(import_jobs.c.id == UUID(found.id))
            .values(technical_failures=3)
        )
    clock.advance(timedelta(days=2))

    response = found.send("reextract")

    assert response.status_code == 202, response.text
    assert response.json() == {"import_id": found.id, "stage": "queued"}
    async with api_uow.owner_transaction(alice.owner_id) as session:
        job = (
            await session.execute(
                select(
                    import_jobs.c.stage,
                    import_jobs.c.next_claim_at,
                    import_jobs.c.technical_failures,
                ).where(import_jobs.c.id == UUID(found.id))
            )
        ).one()
    assert tuple(job) == ("queued", clock.now(), 0)
    shown = found.shown()
    assert (shown["stage"], shown["revision"]) == ("queued", revision)
    # Nothing of the new extraction is there yet, and nothing of it is resumed.
    assert shown["progress"] == {"chunks_saved": 0}
    assert found.items() == {}


async def test_the_next_claim_starts_a_new_attempt(
    api_uow: UnitOfWork, alice: Owner, clock: FixedClock
) -> None:
    found = alice.imported()
    found.requeue()

    claimed = alice.extractor.claim().json()

    assert claimed["job_id"] == found.id
    assert claimed["attempt"]["attempt_no"] == 2
    assert claimed["attempt"]["resumed"] is False
    assert claimed["checkpoint"]["next_chunk_no"] == 1
    assert found.shown()["stage"] == "reading"
    # Its lease runs out as any other job's does.
    clock.advance(timedelta(hours=1))
    assert found.shown()["stage"] == "queued"
    alice.extractor.claimed = None
    found.extract()
    async with api_uow.owner_transaction(alice.owner_id) as session:
        attempts = await session.execute(
            select(import_attempts.c.attempt_no, import_attempts.c.status)
            .where(import_attempts.c.job_id == UUID(found.id))
            .order_by(import_attempts.c.attempt_no)
        )
        assert [tuple(row) for row in attempts] == [(1, "completed"), (2, "completed")]


def test_a_repeated_completion_changes_nothing(alice: Owner) -> None:
    found = alice.imported()
    found.map_accounts()
    found.change(COFFEE, decision="create")
    found.reextract()
    shown, items = found.shown(), found.items()

    again = alice.extractor.complete(recorded(RECORDING, "complete"))

    assert again.status_code == 200
    assert again.headers["Idempotent-Replayed"] == "true"
    assert (found.shown(), found.items()) == (shown, items)


def test_withdrawn_consent_fails_the_next_claim(alice: Owner) -> None:
    alice.allow_cloud_processing(allowed=True)
    found = alice.imported()
    found.requeue()
    alice.allow_cloud_processing(allowed=False)
    alice.extractor.inference_location = "external"

    claimed = alice.extractor.claim()

    assert claimed.status_code == 204
    shown = found.shown()
    assert (shown["stage"], shown["failure_reason"]) == (
        "failed",
        "cloud_processing_disabled",
    )


def test_consent_given_since_the_first_extraction_is_enough(alice: Owner) -> None:
    found = alice.imported()
    alice.allow_cloud_processing(allowed=True)
    found.requeue()
    alice.extractor.inference_location = "external"

    claimed = alice.extractor.claim()

    assert claimed.status_code == 200
    assert claimed.json()["processing"] == {"external_inference_allowed": True}


# What is refused.


def test_a_committed_import_is_never_extracted_again(alice: Owner) -> None:
    found = alice.imported()
    found.map_accounts()
    assert found.send("commit").status_code == 200

    response = found.send("reextract")

    assert refused(response) == (409, "import_not_in_review")
    assert found.shown()["stage"] == "committed"
    assert alice.extractor.claim().status_code == 204


def test_an_import_that_waits_already_is_refused(alice: Owner) -> None:
    found = alice.imported()
    found.requeue()

    assert refused(found.send("reextract")) == (409, "import_not_in_review")


@pytest.mark.parametrize("off_by", [-1, 1], ids=["behind", "ahead"])
def test_a_stale_revision_is_refused(alice: Owner, off_by: int) -> None:
    found = alice.imported()
    found.map_accounts()
    revision = found.shown()["revision"]

    response = found.send("reextract", revision + off_by)

    assert refused(response) == (409, "stale_revision")
    assert response.json()["error"]["current_revision"] == revision
    assert found.shown()["stage"] == "review"


def test_the_draft_before_the_re_extraction_can_not_be_committed(
    alice: Owner,
) -> None:
    """A client that hasn't read the new draft has only the earlier revision."""
    found = alice.imported()
    found.map_accounts()
    revision = found.shown()["revision"]
    found.reextract()

    assert refused(found.send("commit", revision)) == (409, "stale_revision")


def test_boris_gets_404_for_alices_import(alice: Owner, boris: Owner) -> None:
    found = alice.imported()

    response = Import(boris, found.id).send("reextract", revision=1)

    assert refused(response) == (404, "not_found")
    assert found.shown()["stage"] == "review"


async def test_an_import_whose_original_is_gone_stays_in_review(
    api_uow: UnitOfWork, original_store: OriginalStore, alice: Owner
) -> None:
    """No extractor could read it again: the job would only fail, and take the
    owner's review with it."""
    found = alice.imported()
    async with api_uow.owner_transaction(alice.owner_id) as session:
        [key] = await session.scalars(select(stored_files.c.storage_key))
    await original_store.delete(key)
    downloaded = alice.client.get(f"{IMPORTS}/{found.id}/file", headers=alice.headers)
    assert refused(downloaded) == (409, "original_unavailable")

    assert refused(found.send("reextract")) == (409, "original_unavailable")
    assert found.shown()["stage"] == "review"


async def test_a_commit_and_a_re_extraction_at_once_never_both_happen(
    api_uow: UnitOfWork, alice: Owner, clock: FixedClock
) -> None:
    for race in range(RACES):
        found = alice.imported()
        found.map_accounts()
        for seq in found.items():
            found.change(seq, decision="skip", reason=f"Race {race}")

        committed, requeued = await raced(api_uow, clock, found)

        refusals = [
            type(each)
            for each in (committed, requeued)
            if isinstance(each, BaseException)
        ]
        assert refusals == [ImportNotInReview], race
        if isinstance(committed, BaseException):
            assert found.shown()["stage"] == "queued"
            # The next race's claim must find its own import.
            found.extract()
        else:
            assert found.shown()["stage"] == "committed"


async def raced(
    uow: UnitOfWork, clock: FixedClock, found: Import
) -> tuple[object, object]:
    """A commit and a re-extraction of the import, released together."""
    owner, import_id = found.owner.owner_id, UUID(found.id)
    revision: int = found.shown()["revision"]
    barrier = asyncio.Barrier(2)

    async def committing() -> object:
        async with barrier:
            pass
        request = CommitRequest(expected_revision=revision)
        return await commit.commit(uow, clock, owner, import_id, request)

    async def requeueing() -> object:
        async with barrier:
            pass
        request = ReextractRequest(expected_revision=revision)
        return await service.reextract(uow, clock, owner, import_id, request)

    return await asyncio.gather(committing(), requeueing(), return_exceptions=True)


async def test_a_re_extraction_is_compared_and_saved_in_batches(
    api_uow: UnitOfWork, alice: Owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As many statements for sixty items as for two."""
    save = results.save_draft
    statements: list[int] = []

    async def counted(
        session: AsyncSession, draft_of: results.DraftOf, chunk_count: int
    ) -> results.SavedDraft:
        sent: list[object] = []

        def note(*args: object) -> None:
            sent.append(args[2])

        event.listen(Engine, "before_cursor_execute", note)
        try:
            return await save(session, draft_of, chunk_count)
        finally:
            event.remove(Engine, "before_cursor_execute", note)
            statements.append(len(sent))

    for copies in (1, 30):

        def repeated(chunk: Json) -> None:
            chunk["items"] = [
                {**item, "external_id": f"T-{number}"}
                for number in range(copies)  # noqa: B023 - called in this iteration
                for item in chunk["items"][:SECOND_COFFEE]
            ]

        found = alice.imported()
        found.reextract(repeated)
        async with api_uow.owner_transaction(alice.owner_id) as session:
            await session.execute(
                update(draft_items)
                .where(draft_items.c.job_id == UUID(found.id))
                .values(
                    status="decided",
                    decision="skip",
                    decision_reason="Not mine",
                    decided_revision=2,
                )
            )
        with monkeypatch.context() as patched:
            patched.setattr(results, "save_draft", counted)
            found.reextract(repeated)
        assert len(found.items(status="decided", limit="200")) == 2 * copies

    assert statements[0] == statements[1] > 0


async def test_the_earlier_attempts_items_stay_as_they_were(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    """Both drafts are kept: the record of what the owner decided on what."""
    found = alice.imported()
    found.map_accounts()
    found.change(COFFEE, decision="create")
    found.reextract(bigger_coffee)

    async with api_uow.owner_transaction(alice.owner_id) as session:
        stored = await session.execute(
            select(import_attempts.c.attempt_no, func.count(draft_items.c.id))
            .join_from(
                import_attempts,
                draft_items,
                draft_items.c.attempt_id == import_attempts.c.id,
            )
            .where(import_attempts.c.job_id == UUID(found.id))
            .group_by(import_attempts.c.attempt_no)
            .order_by(import_attempts.c.attempt_no)
        )
        assert [tuple(row) for row in stored] == [(1, 4), (2, 4)]
        decisions = await session.scalars(
            select(draft_items.c.decision)
            .where(draft_items.c.seq == COFFEE)
            .order_by(draft_items.c.id)
        )
        assert list(decisions) == ["create", None]

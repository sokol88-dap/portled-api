"""A10 (spec §8): corrections and recovery, the correction part.

A historical debit at Bank A is corrected and a fee is voided, each with its
reason. The originals stay traceable, the balances are restated, and a retry on
the stale revision gets ``409``.

The extraction part: an extractor stopped after a chunk is taken over once its
lease expires, and the job resumes from that chunk to the same draft as an
uninterrupted run. A request repeated after its response was lost adds nothing
(docs/testing.md#failure-injection).
"""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from src.common.clock import FixedClock
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from src.imports.tables import (
    document_fragments,
    draft_items,
    evidence_refs,
    import_chunks,
    job_leases,
)
from support.controlled_extractor import (
    CSV_BANK_A,
    ControlledExtractor,
    recorded,
    statement,
)

if TYPE_CHECKING:
    from conftest import IdentityProvider

INSTITUTIONS = "/api/v1/institutions"
ACCOUNTS = "/api/v1/accounts"
OPERATIONS = "/api/v1/operations"
POSITIONS = "/api/v1/positions"
OPENED_ON = "2026-09-01"
END_OF_SEPTEMBER = "2026-09-30"
END_OF_OCTOBER = "2026-10-31"
CORRECTED = "The statement shows 250 GEL for the rent."
VOIDED = "The fee was entered twice."

type Json = dict[str, Any]


def created(response: httpx2.Response) -> Json:
    assert response.status_code == 201, response.text
    body: Json = response.json()
    return body


@dataclass(frozen=True, slots=True)
class BankA:
    """Alice's account at Bank A, with a month of history in lari."""

    client: TestClient
    headers: dict[str, str]
    account_id: str
    rent: Json
    fee: Json

    def lari(self, kind: str, quantity: str, booked_on: str) -> Json:
        return {
            "type": kind,
            "account_id": self.account_id,
            "currency": "GEL",
            "quantity": quantity,
            "booked_on": booked_on,
        }

    def correct(self, operation_id: str, body: Json) -> httpx2.Response:
        return self.client.post(
            f"{OPERATIONS}/{operation_id}/corrections", json=body, headers=self.headers
        )

    def operation(self, operation_id: str) -> Json:
        response = self.client.get(f"{OPERATIONS}/{operation_id}", headers=self.headers)
        assert response.status_code == 200, response.text
        body: Json = response.json()
        return body

    def balance(self, as_of: str) -> Decimal:
        response = self.client.get(
            POSITIONS,
            params={"as_of": as_of, "account_id": self.account_id},
            headers=self.headers,
        )
        assert response.status_code == 200, response.text
        [position] = response.json()["positions"]
        return Decimal(position["quantity"])


@pytest.fixture
def bank_a(client: TestClient, identity_provider: IdentityProvider) -> BankA:
    headers = identity_provider.bearer("alice")

    def post(path: str, body: Json) -> Json:
        return created(client.post(path, json=body, headers=headers))

    bank = post(INSTITUTIONS, {"name": "Bank A", "type": "bank", "country": "GE"})
    account_id: str = post(
        ACCOUNTS,
        {
            "kind": "bank",
            "label": "Bank A",
            "tracking_mode": "ledger",
            "institution_id": bank["id"],
            "opened_on": OPENED_ON,
        },
    )["id"]
    history = BankA(client, headers, account_id, {}, {})
    salary = post(OPERATIONS, history.lari("cash_in", "1000", OPENED_ON))
    rent = post(OPERATIONS, history.lari("cash_out", "200", "2026-09-10"))
    fee = post(
        OPERATIONS,
        {
            "type": "fee",
            "account_id": account_id,
            "asset_id": salary["movements"][0]["asset_id"],
            "amount": "5",
            "booked_on": "2026-09-15",
        },
    )
    post(OPERATIONS, history.lari("cash_out", "100", "2026-10-01"))
    return BankA(client, headers, account_id, rent, fee)


def test_a_corrected_debit_keeps_its_original_and_restates_the_balance(
    bank_a: BankA,
) -> None:
    corrected = created(
        bank_a.correct(
            bank_a.rent["id"],
            {
                "expected_revision": 1,
                "reason": CORRECTED,
                "replace": bank_a.lari("cash_out", "250", "2026-09-10"),
            },
        )
    )

    original, replacement = bank_a.operation(bank_a.rent["id"])["revisions"]
    assert (original["kind"], original["payload"]["quantity"]) == ("original", "200")
    assert (replacement["kind"], replacement["reason"]) == ("replace", CORRECTED)
    [change] = corrected["balances"]
    assert Decimal(change["before"]["quantity"]) == Decimal(695)
    assert Decimal(change["after"]["quantity"]) == Decimal(645)
    assert bank_a.balance(END_OF_SEPTEMBER) == Decimal(745)
    assert bank_a.balance(END_OF_OCTOBER) == Decimal(645)


def test_a_voided_fee_keeps_its_original_and_restates_the_balance(
    bank_a: BankA,
) -> None:
    created(
        bank_a.correct(
            bank_a.fee["id"], {"expected_revision": 1, "reason": VOIDED, "void": True}
        )
    )

    voided = bank_a.operation(bank_a.fee["id"])
    assert (voided["status"], voided["movements"]) == ("voided", [])
    original, void = voided["revisions"]
    assert (original["kind"], original["payload"]["amount"]) == ("original", "5")
    assert (void["kind"], void["reason"]) == ("void", VOIDED)
    assert bank_a.balance(END_OF_SEPTEMBER) == Decimal(800)


def test_a_retry_on_the_stale_revision_gets_409_and_changes_nothing(
    bank_a: BankA,
) -> None:
    correction = {
        "expected_revision": 1,
        "reason": CORRECTED,
        "replace": bank_a.lari("cash_out", "250", "2026-09-10"),
    }
    created(bank_a.correct(bank_a.rent["id"], correction))
    before = bank_a.operation(bank_a.rent["id"])

    retried = bank_a.correct(bank_a.rent["id"], correction)

    assert retried.status_code == 409, retried.text
    error = retried.json()["error"]
    assert (error["reason"], error["current_revision"]) == ("stale_revision", 2)
    assert bank_a.operation(bank_a.rent["id"]) == before
    assert bank_a.balance(END_OF_OCTOBER) == Decimal(645)


IMPORTS = "/api/v1/imports"
ME = "/api/v1/auth/me"
PAST_THE_LEASE = timedelta(seconds=121)


def uploaded(client: TestClient, headers: dict[str, str]) -> str:
    response = client.post(
        IMPORTS,
        files={"file": ("statement.csv", statement(CSV_BANK_A))},
        headers=headers,
    )
    assert response.status_code == 202, response.text
    import_id: str = response.json()["import_id"]
    return import_id


def owner_of(client: TestClient, headers: dict[str, str]) -> OwnerId:
    return OwnerId(UUID(client.get(ME, headers=headers).json()["id"]))


async def draft_of(
    uow: UnitOfWork, owner: OwnerId, job_id: str
) -> list[tuple[int, str, str, list[str], str]]:
    """Each item's evidence as it reads, without IDs."""
    async with uow.owner_transaction(owner) as session:
        found = await session.execute(
            select(
                draft_items.c.seq,
                draft_items.c.kind,
                document_fragments.c.locator,
                evidence_refs.c.fields,
                evidence_refs.c.excerpt,
            )
            .join(draft_items, draft_items.c.id == evidence_refs.c.draft_item_id)
            .join(
                document_fragments,
                document_fragments.c.id == evidence_refs.c.fragment_id,
            )
            .where(evidence_refs.c.job_id == UUID(job_id))
            .order_by(draft_items.c.seq, document_fragments.c.locator)
        )
        return [
            (row.seq, row.kind, row.locator, row.fields, row.excerpt) for row in found
        ]


async def row_counts(uow: UnitOfWork, owner: OwnerId, job_id: str) -> dict[str, int]:
    """The job's chunks, draft items and evidence."""
    job = UUID(job_id)
    async with uow.owner_transaction(owner) as session:
        chunks = await session.scalar(
            select(func.count())
            .select_from(import_chunks)
            .join(job_leases, job_leases.c.id == import_chunks.c.lease_id)
            .where(job_leases.c.job_id == job)
        )
        items = await session.scalar(
            select(func.count()).where(draft_items.c.job_id == job)
        )
        evidence = await session.scalar(
            select(func.count()).where(evidence_refs.c.job_id == job)
        )
    return {"chunks": chunks or 0, "items": items or 0, "evidence": evidence or 0}


@pytest.mark.usefixtures("empty_queue")
async def test_an_extractor_stopped_after_a_chunk_is_taken_over_and_resumed(
    client: TestClient,
    clock: FixedClock,
    identity_provider: IdentityProvider,
    api_uow: UnitOfWork,
) -> None:
    alice = identity_provider.bearer("alice")
    boris = identity_provider.bearer("boris")
    import_id = uploaded(client, alice)
    stopped = ControlledExtractor(client, identity_provider.service_token())
    stopped.claim()
    stopped.heartbeat("extracting", chunks_total=2)
    assert stopped.put_chunk(1).status_code == 201

    clock.advance(PAST_THE_LEASE)
    resumed = ControlledExtractor(
        client, identity_provider.service_token(), instance_id="controlled-2"
    )
    assert resumed.claim().status_code == 200
    checkpoint = resumed.checkpoint()
    stale = stopped.put_chunk(2)
    completed = resumed.run()

    assert (checkpoint["next_chunk_no"], checkpoint["carry_in"]) == (
        2,
        recorded(CSV_BANK_A, "chunk-1")["carry_out"],
    )
    assert (stale.status_code, stale.json()["error"]["lease_status"]) == (
        409,
        "superseded",
    )
    assert completed.json()["stage"] == "checking"
    uninterrupted_id = uploaded(client, boris)
    uninterrupted = ControlledExtractor(
        client, identity_provider.service_token(), instance_id="controlled-3"
    )
    assert uninterrupted.run().status_code == 200
    resumed_draft = await draft_of(api_uow, owner_of(client, alice), import_id)
    assert resumed_draft == await draft_of(
        api_uow, owner_of(client, boris), uninterrupted_id
    )
    assert await row_counts(api_uow, owner_of(client, alice), import_id) == {
        "chunks": 2,
        "items": 6,
        "evidence": 8,
    }


@pytest.mark.usefixtures("empty_queue")
async def test_a_chunk_and_a_completion_repeated_after_a_lost_response_add_nothing(
    client: TestClient, identity_provider: IdentityProvider, api_uow: UnitOfWork
) -> None:
    alice = identity_provider.bearer("alice")
    import_id = uploaded(client, alice)
    extractor = ControlledExtractor(client, identity_provider.service_token())
    extractor.claim()
    extractor.put_chunk(1)
    owner = owner_of(client, alice)
    after_the_chunk = await row_counts(api_uow, owner, import_id)

    repeated_chunk = extractor.put_chunk(1)
    after_the_repeated_chunk = await row_counts(api_uow, owner, import_id)
    extractor.put_chunk(2)
    extractor.complete()
    after_the_completion = await row_counts(api_uow, owner, import_id)
    repeated_completion = extractor.complete()

    for repeated in (repeated_chunk, repeated_completion):
        assert (repeated.status_code, repeated.headers["Idempotent-Replayed"]) == (
            200,
            "true",
        )
    assert after_the_chunk == after_the_repeated_chunk
    assert after_the_completion == await row_counts(api_uow, owner, import_id)
    assert after_the_completion == {"chunks": 2, "items": 6, "evidence": 8}

"""Completing an attempt: its saved chunks become draft items and evidence once, in
one transaction, with the issues of the checks on their items, and the job goes on
to ``review`` (docs/import-pipeline.md#extraction-results-and-checkpoints,
docs/import-pipeline.md#validation-checks)."""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from src.api.app import create_app
from src.auth.identity import ServiceCaller
from src.common.clock import FixedClock
from src.common.errors import LeaseLost
from src.common.ids import OwnerId
from src.config import ApiSettings
from src.db.uow import UnitOfWork
from src.imports import jobs, repository
from src.imports.core.results import ChunkResult, CompleteRequest
from src.imports.core.retries import RetryPolicy
from src.imports.internal_schemas import ClaimRequest
from src.imports.jobs import JobQueue, LeaseTerms
from src.imports.object_store import OriginalStore
from src.imports.repository import StorageState
from src.imports.service import UNAVAILABLE_DETAIL
from src.imports.tables import (
    document_fragments,
    draft_items,
    evidence_refs,
    import_account_refs,
    import_attempts,
    import_jobs,
    job_leases,
    stored_files,
)
from support.contract import response_violations
from support.controlled_extractor import (
    CSV_BANK_A,
    ControlledExtractor,
    extractor_info,
    recorded,
    statement,
)

if TYPE_CHECKING:
    from conftest import IdentityProvider, MakeUser, Serve, UploadDirectly

pytestmark = pytest.mark.usefixtures("empty_queue")

IMPORTS = "/api/v1/imports"
ME = "/api/v1/auth/me"
ACCOUNTS = "/api/v1/accounts"
COMPLETE = ("/jobs/{job_id}/complete", "post")
WALLET = {"kind": "wallet", "label": "Wallet", "tracking_mode": "ledger"}
RACES = 20

type Json = dict[str, Any]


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


def error_of(response: httpx2.Response) -> Json:
    error: Json = response.json()["error"]
    return error


async def issues_by_seq(
    uow: UnitOfWork, owner: OwnerId, job_id: str
) -> dict[int, list[Json]]:
    """Each draft item's stored issues, by its ``seq``."""
    async with uow.owner_transaction(owner) as session:
        found = await session.execute(
            select(draft_items.c.seq, draft_items.c.issues)
            .where(draft_items.c.job_id == UUID(job_id))
            .order_by(draft_items.c.seq)
        )
        return {row.seq: row.issues for row in found}


def codes_by_seq(issues: dict[int, list[Json]]) -> dict[int, list[str]]:
    return {seq: [issue["code"] for issue in found] for seq, found in issues.items()}


UNMAPPED = {
    "code": "account_unmapped",
    "severity": "blocking",
    "source": "api",
    "fields": ["account_ref"],
}
# The pending card hold: an amount in "$", which the extractor left without a
# currency, so its section can't be reconciled either.
UNRESOLVED: Json = {
    "code": "reconciliation_insufficient_data",
    "severity": "warning",
    "source": "api",
    "fields": [],
    "detail": {
        "section_ref": "s1",
        "account_ref": "acc-1234",
        "currency": "GEL",
        "uncounted_items": "1",
    },
}
UNCOUNTED: Json = {
    "code": "reconciliation_insufficient_data",
    "severity": "warning",
    "source": "api",
    "fields": [],
    "detail": {
        "section_ref": "s1",
        "account_ref": "acc-1234",
        "uncounted": "unclassified",
    },
}
AMBIGUOUS = {
    "code": "currency_ambiguous",
    "severity": "blocking",
    "source": "api",
    "fields": ["currency"],
}


async def merged_rows(
    uow: UnitOfWork, owner: OwnerId, job_id: str
) -> tuple[int, int, int]:
    """The job's draft items, evidence and account refs."""
    async with uow.owner_transaction(owner) as session:
        counted = [
            (
                await session.execute(
                    select(func.count()).where(table.c.job_id == UUID(job_id))
                )
            ).scalar_one()
            for table in (draft_items, evidence_refs, import_account_refs)
        ]
    return counted[0], counted[1], counted[2]


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def extractor(
    client: TestClient, identity_provider: IdentityProvider
) -> ControlledExtractor:
    return ControlledExtractor(client, identity_provider.service_token())


@pytest.fixture
def saved(
    client: TestClient, alice: dict[str, str], extractor: ControlledExtractor
) -> ControlledExtractor:
    """Alice's statement, with both chunks saved."""
    uploaded(client, alice)
    assert extractor.claim().status_code == 200
    assert extractor.put_chunk(1).status_code == 201
    assert extractor.put_chunk(2).status_code == 201
    return extractor


async def test_the_synthetic_csv_reaches_review_through_the_controlled_extractor(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    import_id = uploaded(client, alice)

    response = extractor.run()

    assert response.status_code == 200, response.text
    assert response_violations(*COMPLETE, response) == []
    assert response.json() == {
        "job_id": import_id,
        "attempt_id": extractor.attempt_id(),
        "stage": "review",
        "item_count": 7,
    }
    async with api_uow.owner_transaction(owner_of(client, alice)) as session:
        job = (
            await session.execute(
                select(import_jobs).where(import_jobs.c.id == UUID(import_id))
            )
        ).one()
        attempt = (
            await session.execute(
                select(import_attempts).where(
                    import_attempts.c.id == UUID(extractor.attempt_id())
                )
            )
        ).one()
        lease = (
            await session.execute(
                select(job_leases).where(job_leases.c.attempt_id == attempt.id)
            )
        ).one()
    complete = recorded(CSV_BANK_A, "complete")
    assert (job.stage, job.current_lease_id) == ("review", None)
    assert (attempt.status, attempt.coverage, attempt.usage) == (
        "completed",
        complete["coverage"],
        complete["usage"],
    )
    assert attempt.finished_at is not None
    assert lease.end_reason == "completed"
    assert await merged_rows(api_uow, owner_of(client, alice), import_id) == (7, 9, 1)


async def test_the_synthetic_csvs_issues_are_stored_on_their_items(
    client: TestClient,
    alice: dict[str, str],
    saved: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    """Its account isn't mapped yet, and its "$" row is ambiguous, which leaves
    its section unreconciled."""
    saved.complete()

    issues = await issues_by_seq(api_uow, owner_of(client, alice), saved.job_id())

    assert issues == {
        1: [UNMAPPED, UNRESOLVED],
        2: [UNMAPPED],
        3: [UNMAPPED],
        4: [UNMAPPED],
        5: [AMBIGUOUS, UNMAPPED, UNCOUNTED],
        6: [UNMAPPED],
        7: [UNMAPPED, UNRESOLVED],
    }


async def test_an_account_mapped_to_the_owners_own_has_no_unmapped_issue(
    client: TestClient,
    alice: dict[str, str],
    identity_provider: IdentityProvider,
    extractor: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    """Boris's account, suggested for Alice's statement, is dropped: the account
    stays unmapped."""
    own = client.post(ACCOUNTS, json=WALLET, headers=alice).json()["id"]
    foreign = client.post(
        ACCOUNTS, json=WALLET, headers=identity_provider.bearer("boris")
    ).json()["id"]
    uploaded(client, alice)
    extractor.claim()
    body = recorded(CSV_BANK_A, "chunk-1")
    account = body["accounts"][0]
    body["accounts"] = [
        {**account, "suggested_account_id": own},
        {**account, "ref": "acc-9999", "suggested_account_id": foreign},
    ]
    body["items"][2]["account_ref"] = "acc-9999"
    extractor.put_chunk(1, body)

    extractor.complete({**recorded(CSV_BANK_A, "complete"), "chunk_count": 1})

    issues = await issues_by_seq(api_uow, owner_of(client, alice), extractor.job_id())
    assert codes_by_seq(issues) == {
        1: ["reconciliation_insufficient_data"],
        2: [],
        3: ["account_unmapped", "reconciliation_insufficient_data"],
    }


async def test_the_extractors_issues_are_stored_as_reported(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    uploaded(client, alice)
    extractor.claim()
    extractor.put_chunk(1)
    body = recorded(CSV_BANK_A, "chunk-2")
    body["items"][2]["extractor_issues"] = [
        {"code": "ocr_correction_unconfirmed", "fields": ["amount"]},
        {
            "code": "ambiguous_layout",
            "fields": ["direction"],
            "detail_code": "two_amount_columns",
        },
    ]
    extractor.put_chunk(2, body)

    extractor.complete()

    issues = await issues_by_seq(api_uow, owner_of(client, alice), extractor.job_id())
    assert issues[6] == [
        {
            "code": "ocr_correction_unconfirmed",
            "severity": "blocking",
            "source": "extractor",
            "fields": ["amount"],
        },
        {
            "code": "ambiguous_layout",
            "severity": "warning",
            "source": "extractor",
            "fields": ["direction"],
            "detail_code": "two_amount_columns",
        },
        UNMAPPED,
    ]


async def test_a_spreadsheets_amounts_must_be_its_cells_stored_values(
    client: TestClient,
    alice: dict[str, str],
    saved: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    """The extractor says the document is an XLSX, but its rows carry no cells."""
    complete = recorded(CSV_BANK_A, "complete")
    complete["document"]["detected_format"] = "xlsx"

    saved.complete(complete)

    issues = await issues_by_seq(api_uow, owner_of(client, alice), saved.job_id())
    assert {
        seq: "amount_not_in_excerpt" in codes
        for seq, codes in codes_by_seq(issues).items()
    } == dict.fromkeys(range(1, 8), True)


async def test_a_section_that_does_not_reconcile_has_a_discrepancy_on_its_balances(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    """The closing balance's row says 1356.00, where the movements make 1356.65.
    The statement has no hold in "$"."""
    uploaded(client, alice)
    extractor.claim()
    extractor.put_chunk(1)
    body = recorded(CSV_BANK_A, "chunk-2")
    closing_row = "30.11.2026 | Closing balance | 1356.00 | GEL"
    body["fragments"][3]["text"] = closing_row
    transfer, _, interest, closing = body["items"]
    closing["amount"] = "1356.00"
    closing["evidence"][0]["excerpt"] = closing_row
    body["items"] = [
        {**entry, "item_no": item_no}
        for item_no, entry in enumerate((transfer, interest, closing), start=1)
    ]
    extractor.put_chunk(2, body)

    extractor.complete()

    issues = await issues_by_seq(api_uow, owner_of(client, alice), extractor.job_id())
    discrepancy = {
        "code": "reconciliation_discrepancy",
        "severity": "blocking",
        "source": "api",
        "fields": ["amount"],
        "detail": {
            "section_ref": "s1",
            "account_ref": "acc-1234",
            "currency": "GEL",
            "opening": "500.00",
            "movements": "856.65",
            "closing": "1356.00",
            "difference": "-0.65",
        },
    }
    assert (issues[1], issues[6]) == (
        [UNMAPPED, discrepancy],
        [UNMAPPED, discrepancy],
    )
    assert codes_by_seq(issues)[2] == ["account_unmapped"]


async def test_an_earlier_chunks_fragment_is_read_with_that_chunks_conventions(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    """The card payment is extracted in chunk 2 from row 7 of chunk 1, which reads
    12.11.2026 as DMY and -45.50 with a decimal point. Chunk 2 has the other
    conventions, MDY and a decimal comma: they never apply to row 7."""
    uploaded(client, alice)
    extractor.claim()
    first = recorded(CSV_BANK_A, "chunk-1")
    payment = first["items"].pop(2)
    extractor.put_chunk(1, first)
    second = recorded(CSV_BANK_A, "chunk-2")
    second["carry_out"]["date_convention"] = {"order": "MDY", "separator": "."}
    second["carry_out"]["number_convention"] = {
        "decimal_separator": ",",
        "thousands_separator": ".",
        "negative_style": "minus_sign",
    }
    second["items"] = [{**payment, "item_no": 1}]
    assert extractor.put_chunk(2, second).status_code == 201

    extractor.complete()

    issues = await issues_by_seq(api_uow, owner_of(client, alice), extractor.job_id())
    assert issues[3] == [UNMAPPED]


async def test_a_transfer_its_row_shows_in_dollars_is_not_counted_as_gel(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    """Without the hold, and with the transfer shown in "$" but read as GEL, the
    balances would look clean. The currency is checked before anything counts."""
    uploaded(client, alice)
    extractor.claim()
    extractor.put_chunk(1)
    body = recorded(CSV_BANK_A, "chunk-2")
    transfer, _, interest, closing = body["items"]
    row = "20.11.2026 | Transfer to deposit | -300.00 | $"
    body["fragments"][0]["text"] = row
    transfer["evidence"][0]["excerpt"] = row
    body["items"] = [
        {**entry, "item_no": item_no}
        for item_no, entry in enumerate((transfer, interest, closing), start=1)
    ]
    extractor.put_chunk(2, body)

    extractor.complete()

    issues = await issues_by_seq(api_uow, owner_of(client, alice), extractor.job_id())
    insufficient = {
        **UNRESOLVED,
        "detail": {**UNRESOLVED["detail"], "uncounted_items": "1"},
    }
    assert issues[1] == [UNMAPPED, insufficient]
    assert issues[6] == [UNMAPPED, insufficient]
    assert codes_by_seq(issues)[4] == [
        "currency_ambiguous",
        "account_unmapped",
        "reconciliation_insufficient_data",
    ]


OF_NO_SECTION: Json = {
    "code": "reconciliation_insufficient_data",
    "severity": "warning",
    "source": "api",
    "fields": [],
    "detail": {"account_ref": "acc-1234", "currency": "GEL", "uncounted": "section"},
}


@pytest.mark.parametrize(
    ("section_ref", "balances", "transfer"),
    [
        ("s1", [UNMAPPED], [UNMAPPED]),
        (None, [UNMAPPED, UNRESOLVED], [UNMAPPED, OF_NO_SECTION]),
    ],
    ids=["in-its-section", "without-a-section"],
)
async def test_a_transfer_without_a_section_leaves_the_section_unreconciled(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    api_uow: UnitOfWork,
    section_ref: str | None,
    balances: list[Json],
    transfer: list[Json],
) -> None:
    """Without the hold, the CSV reconciles. Its 300 GEL transfer without its
    section could be in s1 or not: no false discrepancy of -300."""
    uploaded(client, alice)
    extractor.claim()
    extractor.put_chunk(1)
    body = recorded(CSV_BANK_A, "chunk-2")
    moved, _, interest, closing = body["items"]
    moved["section_ref"] = section_ref
    body["items"] = [
        {**entry, "item_no": item_no}
        for item_no, entry in enumerate((moved, interest, closing), start=1)
    ]
    extractor.put_chunk(2, body)

    extractor.complete()

    issues = await issues_by_seq(api_uow, owner_of(client, alice), extractor.job_id())
    assert (issues[1], issues[4], issues[6]) == (balances, transfer, balances)


async def test_the_hold_without_a_section_leaves_the_section_unreconciled(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    """The hold in "$" could be in s1 or not: no false clean result."""
    uploaded(client, alice)
    extractor.claim()
    extractor.put_chunk(1)
    body = recorded(CSV_BANK_A, "chunk-2")
    body["items"][1]["section_ref"] = None
    extractor.put_chunk(2, body)

    extractor.complete()

    issues = await issues_by_seq(api_uow, owner_of(client, alice), extractor.job_id())
    hold = {
        **UNCOUNTED,
        "detail": {"account_ref": "acc-1234", "uncounted": "unclassified"},
    }
    assert (issues[1], issues[5], issues[7]) == (
        [UNMAPPED, UNRESOLVED],
        [AMBIGUOUS, UNMAPPED, hold],
        [UNMAPPED, UNRESOLVED],
    )


async def test_a_cell_range_of_one_cell_completes_to_review(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    """The card payment's amount also cites one cell, C7, whose range is just
    it."""
    uploaded(client, alice)
    extractor.claim()
    body = recorded(CSV_BANK_A, "chunk-1")
    body["fragments"].append(
        {
            "ref": "c7",
            "kind": "cells",
            "locator": "Statement!C7",
            "sheet": "Statement",
            "cell_range": "C7",
            "text": "-45.50",
            "cells": [{"cell": "C7", "value": "-45.50", "value_type": "number"}],
            "ocr": False,
        }
    )
    body["items"][2]["evidence"].append(
        {"fields": ["amount"], "fragment_refs": ["c7"], "excerpt": "-45.50"}
    )
    extractor.put_chunk(1, body)
    extractor.put_chunk(2)

    response = extractor.complete()

    issues = await issues_by_seq(api_uow, owner_of(client, alice), extractor.job_id())
    assert (response.status_code, response.json()["stage"]) == (200, "review")
    assert issues[3] == [UNMAPPED]


async def test_an_amount_of_a_million_digits_still_reaches_review(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    """The contract's decimal string has no length limit. The amount is kept, it
    is flagged, and it is never summed, which would overflow."""
    uploaded(client, alice)
    extractor.claim()
    extractor.put_chunk(1)
    body = recorded(CSV_BANK_A, "chunk-2")
    body["items"][3]["amount"] = "9" * 1_000_001
    assert extractor.put_chunk(2, body).status_code == 201

    response = extractor.complete()

    issues = await issues_by_seq(api_uow, owner_of(client, alice), extractor.job_id())
    assert (response.status_code, response.json()["stage"]) == (200, "review")
    assert {
        "code": "amount_not_in_excerpt",
        "severity": "blocking",
        "source": "api",
        "fields": ["amount"],
        "detail": {"reason": "scale_exceeded"},
    } in issues[7]
    assert "reconciliation_insufficient_data" in codes_by_seq(issues)[7]


async def test_the_merge_writes_items_evidence_sections_and_account_refs(
    client: TestClient,
    alice: dict[str, str],
    saved: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    saved.complete()

    async with api_uow.owner_transaction(owner_of(client, alice)) as session:
        items = (
            await session.execute(
                select(draft_items)
                .where(draft_items.c.job_id == UUID(saved.job_id()))
                .order_by(draft_items.c.seq)
            )
        ).all()
        evidence = (
            await session.execute(
                select(
                    draft_items.c.seq,
                    document_fragments.c.ref,
                    evidence_refs.c.fields,
                    evidence_refs.c.excerpt,
                )
                .join(draft_items, draft_items.c.id == evidence_refs.c.draft_item_id)
                .join(
                    document_fragments,
                    document_fragments.c.id == evidence_refs.c.fragment_id,
                )
                .where(evidence_refs.c.job_id == UUID(saved.job_id()))
                .order_by(draft_items.c.seq, document_fragments.c.ref)
            )
        ).all()
        sections = (
            await session.execute(
                select(import_attempts.c.sections).where(
                    import_attempts.c.id == UUID(saved.attempt_id())
                )
            )
        ).scalar_one()
        account_ref = (
            await session.execute(
                select(import_account_refs).where(
                    import_account_refs.c.job_id == UUID(saved.job_id())
                )
            )
        ).one()
    assert [
        (item.seq, item.chunk_no, item.kind, item.type, item.account_ref)
        for item in items
    ] == [
        (1, 1, "balance_snapshot", None, "acc-1234"),
        (2, 1, "operation", "cash_in", "acc-1234"),
        (3, 1, "operation", "cash_out", "acc-1234"),
        (4, 2, "operation", "transfer", "acc-1234"),
        (5, 2, "unclassified", None, "acc-1234"),
        (6, 2, "operation", "interest", "acc-1234"),
        (7, 2, "balance_snapshot", None, "acc-1234"),
    ]
    assert items[1].fields["amount"] == "1200.00"
    assert set(items[1].fields) >= {"booked_on", "amount", "currency", "description"}
    assert not set(items[1].fields) & {"item_no", "kind", "evidence", "section_ref"}
    assert [(row.seq, row.ref) for row in evidence] == [
        (1, "r2"),
        (1, "r5"),
        (2, "r6"),
        (3, "r7"),
        (4, "r8"),
        (5, "r9"),
        (6, "r10"),
        (7, "r11"),
        (7, "r2"),
    ]
    assert (evidence[0].fields, evidence[0].excerpt) == (
        ["account_ref"],
        "Account | Current account 1234",
    )
    assert sections == [
        {
            "ref": "s1",
            "title": "Current account 1234",
            "account_refs": ["acc-1234"],
            "currency": "GEL",
            "period_start": "2026-11-01",
            "period_end": "2026-11-30",
        }
    ]
    assert (account_ref.ref, account_ref.label, account_ref.mapped_account_id) == (
        "acc-1234",
        "Current account 1234",
        None,
    )
    assert account_ref.inferred == {
        "number_tail": "1234",
        "currency": "GEL",
        "institution_hint": "Bank A",
    }


async def test_a_suggested_account_is_kept_only_if_it_is_the_owners(
    client: TestClient,
    alice: dict[str, str],
    identity_provider: IdentityProvider,
    extractor: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    own = client.post(ACCOUNTS, json=WALLET, headers=alice).json()["id"]
    foreign = client.post(
        ACCOUNTS, json=WALLET, headers=identity_provider.bearer("boris")
    ).json()["id"]
    uploaded(client, alice)
    extractor.claim()
    body = recorded(CSV_BANK_A, "chunk-1")
    account = body["accounts"][0]
    body["accounts"] = [
        {**account, "suggested_account_id": own},
        {**account, "ref": "acc-9999", "suggested_account_id": foreign},
    ]
    extractor.put_chunk(1, body)

    response = extractor.complete(
        {**recorded(CSV_BANK_A, "complete"), "chunk_count": 1}
    )

    async with api_uow.owner_transaction(owner_of(client, alice)) as session:
        found = await session.execute(
            select(
                import_account_refs.c.ref, import_account_refs.c.mapped_account_id
            ).where(import_account_refs.c.job_id == UUID(extractor.job_id()))
        )
        mapped = {row.ref: row.mapped_account_id for row in found}
    assert response.status_code == 200, response.text
    assert mapped == {"acc-1234": UUID(own), "acc-9999": None}


@pytest.mark.parametrize(("chunk_count", "next_chunk_no"), [(3, 3), (1, 3)])
async def test_a_completion_must_name_the_saved_chunks(
    client: TestClient,
    alice: dict[str, str],
    saved: ControlledExtractor,
    api_uow: UnitOfWork,
    chunk_count: int,
    next_chunk_no: int,
) -> None:
    response = saved.complete(
        {**recorded(CSV_BANK_A, "complete"), "chunk_count": chunk_count}
    )

    error = error_of(response)
    assert (response.status_code, error["reason"], error["next_chunk_no"]) == (
        409,
        "chunks_missing",
        next_chunk_no,
    )
    assert response_violations(*COMPLETE, response) == []
    assert await merged_rows(api_uow, owner_of(client, alice), saved.job_id()) == (
        0,
        0,
        0,
    )


async def test_a_repeated_completion_is_replayed_and_adds_nothing(
    client: TestClient,
    alice: dict[str, str],
    saved: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    """Its first response was lost."""
    first = saved.complete()
    again = saved.complete()

    assert (again.status_code, again.headers.get("Idempotent-Replayed")) == (
        200,
        "true",
    )
    assert again.json() == first.json()
    assert response_violations(*COMPLETE, again) == []
    assert await merged_rows(api_uow, owner_of(client, alice), saved.job_id()) == (
        7,
        9,
        1,
    )


async def test_another_completion_after_the_first_gets_lease_lost(
    saved: ControlledExtractor,
) -> None:
    saved.complete()

    response = saved.complete(
        {
            **recorded(CSV_BANK_A, "complete"),
            "usage": {
                "input_tokens": 1,
                "output_tokens": 1,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "model_requests": 1,
                "duration_ms": 1,
            },
        }
    )

    error = error_of(response)
    assert (response.status_code, error["reason"], error["lease_status"]) == (
        409,
        "lease_lost",
        "completed",
    )


async def test_a_completed_job_is_not_claimed_again(
    client: TestClient,
    saved: ControlledExtractor,
    identity_provider: IdentityProvider,
    clock: FixedClock,
) -> None:
    """In review, nothing more is the extractor's."""
    saved.complete()
    clock.advance(timedelta(days=365))

    another = ControlledExtractor(
        client, identity_provider.service_token(), instance_id="controlled-2"
    )
    assert another.claim().status_code == 204


@pytest.mark.parametrize(
    ("detected_format", "content_type"),
    [
        ("csv", "text/csv"),
        ("xls", "application/vnd.ms-excel"),
        (
            "xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ),
        ("pdf", "application/pdf"),
    ],
)
async def test_the_download_takes_the_detected_format_as_its_content_type(
    client: TestClient,
    alice: dict[str, str],
    saved: ControlledExtractor,
    api_uow: UnitOfWork,
    detected_format: str,
    content_type: str,
) -> None:
    path = f"{IMPORTS}/{saved.job_id()}/file"
    before = client.get(path, headers=alice)
    complete = recorded(CSV_BANK_A, "complete")
    complete["document"]["detected_format"] = detected_format

    saved.complete(complete)

    after = client.get(path, headers=alice)
    async with api_uow.owner_transaction(owner_of(client, alice)) as session:
        stored = (
            await session.execute(
                select(stored_files.c.detected_format)
                .join(import_jobs, import_jobs.c.file_id == stored_files.c.id)
                .where(import_jobs.c.id == UUID(saved.job_id()))
            )
        ).scalar_one()
    assert before.headers["Content-Type"] == "application/octet-stream"
    assert after.headers["Content-Type"] == content_type
    assert (after.content, stored) == (statement(CSV_BANK_A), detected_format)


async def test_a_completion_over_the_byte_limit_is_refused(
    saved: ControlledExtractor,
) -> None:
    response = saved.complete(
        {**recorded(CSV_BANK_A, "complete"), "padding": "x" * 65_536}
    )

    assert (response.status_code, error_of(response)["reason"]) == (
        413,
        "payload_too_large",
    )
    assert response_violations(*COMPLETE, response) == []


def complete_at_once(
    base_url: str, extractor: ControlledExtractor
) -> list[httpx2.Response]:
    """Two requests of the one holder, as after a timeout that wasn't one."""
    barrier = threading.Barrier(2)

    def complete(_racer: int) -> httpx2.Response:
        with httpx2.Client(base_url=base_url) as http:
            racer = ControlledExtractor(
                http, extractor.token, claimed=extractor.claimed
            )
            barrier.wait()
            return racer.complete()

    with ThreadPoolExecutor(2) as racers:
        racing = [racers.submit(complete, racer) for racer in range(2)]
        return [racer.result() for racer in racing]


async def test_two_completions_at_once_merge_once(
    api_settings: ApiSettings,
    clock: FixedClock,
    identity_provider: IdentityProvider,
    make_user: MakeUser,
    upload_directly: UploadDirectly,
    api_uow: UnitOfWork,
    serve: Serve,
) -> None:
    owner = await make_user("alice")
    token = identity_provider.service_token()

    with serve(create_app(api_settings, clock)) as base_url:
        for race in range(RACES):
            job_id = await upload_directly(owner, statement(CSV_BANK_A))
            with httpx2.Client(base_url=base_url) as http:
                extractor = ControlledExtractor(http, token)
                assert extractor.claim().status_code == 200
                extractor.put_chunk(1)
                extractor.put_chunk(2)

            responses = complete_at_once(base_url, extractor)

            statuses = sorted(
                (response.status_code, response.headers.get("Idempotent-Replayed", ""))
                for response in responses
            )
            assert statuses == [(200, ""), (200, "true")], race
            assert await merged_rows(api_uow, owner, str(job_id)) == (7, 9, 1), race


async def test_the_owner_sees_a_completed_import_in_review(
    client: TestClient,
    alice: dict[str, str],
    saved: ControlledExtractor,
    clock: FixedClock,
) -> None:
    """It waits for the owner, not an extractor: no lease makes it look queued."""
    saved.complete()
    clock.advance(timedelta(days=1))

    found = client.get(f"{IMPORTS}/{saved.job_id()}", headers=alice).json()
    review = client.get(IMPORTS, params={"stage": "review"}, headers=alice)
    queued = client.get(IMPORTS, params={"stage": "queued"}, headers=alice)

    assert (found["stage"], found["progress"]) == ("review", {"chunks_saved": 2})
    assert saved.job_id() in [item["id"] for item in review.json()["items"]]
    assert saved.job_id() not in [item["id"] for item in queued.json()["items"]]


async def test_a_fragment_cited_with_other_excerpts_keeps_its_whole_text(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    """Each excerpt supported only its own fields, so the fragment supports all."""
    uploaded(client, alice)
    extractor.claim()
    body = recorded(CSV_BANK_A, "chunk-1")
    body["items"][1]["evidence"] = [
        {"fields": ["amount"], "fragment_refs": ["r6"], "excerpt": "1200.00"},
        {"fields": ["booked_on"], "fragment_refs": ["r6"], "excerpt": "05.11.2026"},
    ]
    extractor.put_chunk(1, body)
    extractor.complete({**recorded(CSV_BANK_A, "complete"), "chunk_count": 1})

    async with api_uow.owner_transaction(owner_of(client, alice)) as session:
        found = (
            await session.execute(
                select(evidence_refs.c.fields, evidence_refs.c.excerpt)
                .join(draft_items, draft_items.c.id == evidence_refs.c.draft_item_id)
                .where(
                    draft_items.c.job_id == UUID(extractor.job_id()),
                    draft_items.c.seq == 2,
                )
            )
        ).one()
    assert (found.fields, found.excerpt) == (
        ["amount", "booked_on"],
        "05.11.2026 | Salary | 1200.00 | GEL",
    )


WAITING_FOR_A_LOCK = text(
    "SELECT count(*) FROM pg_stat_activity"
    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
)
QUEUE_LIMIT = 10
LEASE_TERMS = LeaseTerms(
    lease=timedelta(seconds=120), presign_limit=timedelta(seconds=300)
)
RETRIES = RetryPolicy(max_technical_failures=5, base_seconds=30, max_seconds=3600)


async def until_a_transaction_waits_for_a_lock(engine: AsyncEngine) -> None:
    deadline = time.monotonic() + QUEUE_LIMIT
    async with engine.connect() as connection:
        live = await connection.execution_options(isolation_level="AUTOCOMMIT")
        while not await live.scalar(WAITING_FOR_A_LOCK):
            assert time.monotonic() < deadline, "no transaction waited for the lock"


def as_attempts(name: str, attempt_id: UUID) -> Json:
    return {**recorded(CSV_BANK_A, name), "attempt_id": str(attempt_id)}


async def test_a_completion_locks_its_original_before_its_job(
    api_engine: AsyncEngine,
    api_uow: UnitOfWork,
    original_store: OriginalStore,
    make_user: MakeUser,
    upload_directly: UploadDirectly,
    clock: FixedClock,
) -> None:
    """As a download or ``storage verify`` that marks the original does: the file,
    then its jobs. The completion waits for the marking, which then fails its job,
    rather than holding the job the marking needs."""
    owner = await make_user("alice")
    import_id = await upload_directly(owner, statement(CSV_BANK_A))
    queue = JobQueue(api_uow, original_store, clock, LEASE_TERMS, RETRIES)
    claimed = await jobs.claim(
        queue,
        ServiceCaller(client_id="portled-doc-extractor"),
        ClaimRequest.model_validate(
            {
                "job_types": ["document_extraction"],
                "extractor": extractor_info("controlled-1", "local"),
            }
        ),
    )
    assert claimed is not None
    token = claimed.lease.token
    attempt_id = claimed.attempt.attempt_id
    for chunk_no in (1, 2):
        chunk = as_attempts(f"chunk-{chunk_no}", attempt_id)
        await jobs.save_chunk(
            queue, token, import_id, chunk_no, ChunkResult.model_validate(chunk), chunk
        )
    async with api_uow.owner_transaction(owner) as session:
        found = await repository.find_import(session, import_id)
    assert found is not None
    sent = as_attempts("complete", attempt_id)

    async with api_uow.owner_transaction(owner) as marking:
        assert await repository.change_file_state(
            marking, found.file, StorageState.MISSING
        )
        completion = asyncio.create_task(
            jobs.complete(
                queue, token, import_id, CompleteRequest.model_validate(sent), sent
            )
        )
        await until_a_transaction_waits_for_a_lock(api_engine)
        await repository.fail_open_jobs(
            marking, found.file.id, "original_unavailable", UNAVAILABLE_DETAIL
        )

    with pytest.raises(LeaseLost) as refusal:
        await completion
    assert refusal.value.lease_status == "failed"
    assert await merged_rows(api_uow, owner, str(import_id)) == (0, 0, 0)

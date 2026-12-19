"""Saving a chunk: in order, once, with every cited fragment known, and only by the
holder of the job's live lease (docs/import-pipeline.md#extraction-results-and-
checkpoints)."""

import json
from collections.abc import Iterator
from datetime import datetime, timedelta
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
    import_attempts,
    import_chunks,
    import_jobs,
    job_leases,
)
from support.contract import response_violations
from support.controlled_extractor import (
    CSV_BANK_A,
    ControlledExtractor,
    recorded,
    statement,
)

if TYPE_CHECKING:
    from conftest import IdentityProvider

pytestmark = pytest.mark.usefixtures("empty_queue")

IMPORTS = "/api/v1/imports"
ME = "/api/v1/auth/me"
SETTINGS = "/api/v1/settings"
JOBS = "/internal/v1/jobs"
CHUNKS = ("/jobs/{job_id}/chunks/{chunk_no}", "put")
START = datetime.fromisoformat("2026-12-01T09:00:00+00:00")
LEASE = timedelta(seconds=120)
PAST_THE_LEASE = LEASE + timedelta(seconds=1)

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


async def saved_rows(uow: UnitOfWork, owner: OwnerId, job_id: str) -> tuple[int, int]:
    """The job's chunks and fragments, of every attempt."""
    attempts = select(import_attempts.c.id).where(
        import_attempts.c.job_id == UUID(job_id)
    )
    async with uow.owner_transaction(owner) as session:
        chunks: int = (
            await session.execute(
                select(func.count()).where(import_chunks.c.attempt_id.in_(attempts))
            )
        ).scalar_one()
        fragments: int = (
            await session.execute(
                select(func.count()).where(
                    document_fragments.c.attempt_id.in_(attempts)
                )
            )
        ).scalar_one()
    return chunks, fragments


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def extractor(
    client: TestClient, identity_provider: IdentityProvider
) -> ControlledExtractor:
    return ControlledExtractor(client, identity_provider.service_token())


@pytest.fixture
def claimed(
    client: TestClient, alice: dict[str, str], extractor: ControlledExtractor
) -> ControlledExtractor:
    uploaded(client, alice)
    assert extractor.claim().status_code == 200
    return extractor


async def test_a_chunk_is_saved_once_and_its_repeat_replayed(
    client: TestClient,
    alice: dict[str, str],
    claimed: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    first = claimed.put_chunk(1)
    again = claimed.put_chunk(1)

    assert first.status_code == 201
    assert (again.status_code, again.headers.get("Idempotent-Replayed")) == (
        200,
        "true",
    )
    assert response_violations(*CHUNKS, first) == []
    assert response_violations(*CHUNKS, again) == []
    assert first.json()["next_chunk_no"] == 2
    assert again.json()["digest"] == first.json()["digest"]
    assert await saved_rows(api_uow, owner_of(client, alice), claimed.job_id()) == (
        1,
        7,
    )


async def test_the_same_chunk_in_another_key_order_and_layout_is_a_replay(
    client: TestClient,
    alice: dict[str, str],
    claimed: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    body = {**recorded(CSV_BANK_A, "chunk-1"), "attempt_id": claimed.attempt_id()}
    reordered = dict(reversed(body.items()))

    first = claimed.put_chunk_as_text(1, json.dumps(body))
    again = claimed.put_chunk_as_text(1, json.dumps(reordered, indent=4))

    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["digest"] == first.json()["digest"]
    assert await saved_rows(api_uow, owner_of(client, alice), claimed.job_id()) == (
        1,
        7,
    )


async def test_a_saved_chunk_sent_with_other_content_is_a_conflict(
    client: TestClient,
    alice: dict[str, str],
    claimed: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    claimed.put_chunk(1)
    other = {**recorded(CSV_BANK_A, "chunk-1"), "locator": "rows:1-6"}

    response = claimed.put_chunk(1, other)

    assert (response.status_code, error_of(response)["reason"]) == (
        409,
        "chunk_conflict",
    )
    assert response_violations(*CHUNKS, response) == []
    assert await saved_rows(api_uow, owner_of(client, alice), claimed.job_id()) == (
        1,
        7,
    )


async def test_a_chunk_past_the_next_one_is_out_of_order(
    client: TestClient,
    alice: dict[str, str],
    claimed: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    response = claimed.put_chunk(2)

    error = error_of(response)
    assert (response.status_code, error["reason"], error["next_chunk_no"]) == (
        409,
        "chunk_out_of_order",
        1,
    )
    assert response_violations(*CHUNKS, response) == []
    assert await saved_rows(api_uow, owner_of(client, alice), claimed.job_id()) == (
        0,
        0,
    )


def refused_fields(response: httpx2.Response) -> list[tuple[int, str, str]]:
    return [
        (response.status_code, field["path"], field["reason"])
        for field in error_of(response)["fields"]
    ]


async def test_an_item_citing_an_unknown_fragment_is_refused(
    client: TestClient,
    alice: dict[str, str],
    claimed: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    """Chunk 1 can't cite a fragment of chunk 2."""
    body = recorded(CSV_BANK_A, "chunk-1")
    body["items"][1]["evidence"][0]["fragment_refs"] = ["r9"]

    response = claimed.put_chunk(1, body)

    assert refused_fields(response) == [
        (422, "items.1.evidence.0.fragment_refs.0", "unknown_fragment_ref")
    ]
    assert response_violations(*CHUNKS, response) == []
    assert await saved_rows(api_uow, owner_of(client, alice), claimed.job_id()) == (
        0,
        0,
    )


async def test_a_fragment_ref_of_an_earlier_chunk_is_a_duplicate(
    claimed: ControlledExtractor,
) -> None:
    claimed.put_chunk(1)
    body = recorded(CSV_BANK_A, "chunk-2")
    body["fragments"][0]["ref"] = "r1"

    response = claimed.put_chunk(2, body)

    assert refused_fields(response) == [
        (422, "fragments.0.ref", "duplicate_fragment_ref"),
        (422, "items.0.evidence.0.fragment_refs.0", "unknown_fragment_ref"),
    ]


async def test_a_chunk_numbered_otherwise_than_its_path_is_refused(
    claimed: ControlledExtractor,
) -> None:
    response = claimed.put_chunk(1, {**recorded(CSV_BANK_A, "chunk-1"), "chunk_no": 2})

    assert refused_fields(response) == [(422, "chunk_no", "chunk_no_mismatch")]


async def test_a_chunk_over_the_byte_limit_is_refused(
    client: TestClient,
    alice: dict[str, str],
    claimed: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    body = recorded(CSV_BANK_A, "chunk-1")
    fragment = body["fragments"][0]
    body["fragments"] = [
        {**fragment, "ref": f"big{number}", "text": "x" * 4000} for number in range(600)
    ]

    response = claimed.put_chunk(1, body)

    assert (response.status_code, error_of(response)["reason"]) == (
        413,
        "payload_too_large",
    )
    assert response_violations(*CHUNKS, response) == []
    assert await saved_rows(api_uow, owner_of(client, alice), claimed.job_id()) == (
        0,
        0,
    )


@pytest.mark.parametrize(
    ("taken_over", "lease_status"),
    [(False, "expired"), (True, "superseded")],
    ids=["expired", "taken-over"],
)
async def test_a_stale_lease_saves_nothing(
    client: TestClient,
    alice: dict[str, str],
    claimed: ControlledExtractor,
    identity_provider: IdentityProvider,
    clock: FixedClock,
    api_uow: UnitOfWork,
    taken_over: bool,
    lease_status: str,
) -> None:
    clock.advance(PAST_THE_LEASE)
    if taken_over:
        second = ControlledExtractor(
            client, identity_provider.service_token(), instance_id="controlled-2"
        )
        assert second.claim().status_code == 200

    response = claimed.put_chunk(1)

    error = error_of(response)
    assert (response.status_code, error["reason"], error["lease_status"]) == (
        409,
        "lease_lost",
        lease_status,
    )
    assert response_violations(*CHUNKS, response) == []
    assert await saved_rows(api_uow, owner_of(client, alice), claimed.job_id()) == (
        0,
        0,
    )


async def test_a_saved_chunk_is_progress(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    clock: FixedClock,
    api_uow: UnitOfWork,
) -> None:
    """It resets the technical failures, extends the lease, marks it as having made
    progress, and moves the job on to ``extracting``."""
    import_id = uploaded(client, alice)
    extractor.claim()
    assert extractor.fail("model_unavailable").json()["outcome"] == "requeued"
    clock.advance(timedelta(seconds=30))
    extractor.claim()
    clock.advance(timedelta(seconds=100))

    response = extractor.put_chunk(1)

    async with api_uow.owner_transaction(owner_of(client, alice)) as session:
        job = (
            await session.execute(
                select(import_jobs).where(import_jobs.c.id == UUID(import_id))
            )
        ).one()
        lease = (
            await session.execute(
                select(job_leases).where(job_leases.c.id == job.current_lease_id)
            )
        ).one()
    now = START + timedelta(seconds=130)
    assert response.json()["lease_expires_at"] == "2026-12-01T09:04:10Z"
    assert (job.technical_failures, job.stage) == (0, "extracting")
    assert (lease.progressed, lease.expires_at) == (True, now + LEASE)


async def test_a_withdrawn_consent_fails_the_job_at_the_next_chunk(
    client: TestClient,
    alice: dict[str, str],
    identity_provider: IdentityProvider,
    api_uow: UnitOfWork,
) -> None:
    allowed = client.patch(
        SETTINGS, json={"allow_cloud_processing": True}, headers=alice
    )
    assert allowed.status_code == 200
    import_id = uploaded(client, alice)
    external = ControlledExtractor(
        client, identity_provider.service_token(), inference_location="external"
    )
    external.claim()
    client.patch(SETTINGS, json={"allow_cloud_processing": False}, headers=alice)

    response = external.put_chunk(1)

    found = client.get(f"{IMPORTS}/{import_id}", headers=alice).json()
    assert (response.status_code, error_of(response)["reason"]) == (
        409,
        "cloud_processing_disabled",
    )
    assert (found["stage"], found["failure_reason"]) == (
        "failed",
        "cloud_processing_disabled",
    )
    assert await saved_rows(api_uow, owner_of(client, alice), external.job_id()) == (
        0,
        0,
    )


async def test_a_body_over_the_limit_is_refused_before_it_is_parsed(
    client: TestClient,
    alice: dict[str, str],
    claimed: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    """Whitespace only: unparsable, and too large, which is said first."""
    response = claimed.put_chunk_as_text(1, " " * (2_097_152 + 1))

    assert (response.status_code, error_of(response)["reason"]) == (
        413,
        "payload_too_large",
    )
    assert response_violations(*CHUNKS, response) == []
    assert await saved_rows(api_uow, owner_of(client, alice), claimed.job_id()) == (
        0,
        0,
    )


def test_a_streamed_body_without_a_length_is_held_to_the_limit(
    client: TestClient, claimed: ControlledExtractor
) -> None:
    def streamed() -> Iterator[bytes]:
        yield b'{"attempt_id": "'
        yield b"x" * 65_536
        yield b'"}'

    response = client.post(
        f"{JOBS}/{claimed.job_id()}/heartbeat",
        content=streamed(),
        headers={**claimed.lease_headers(), "Content-Type": "application/json"},
    )

    assert "Content-Length" not in response.request.headers
    assert (response.status_code, error_of(response)["reason"]) == (
        413,
        "payload_too_large",
    )


async def test_a_repeated_chunk_after_a_withdrawal_fails_the_job(
    client: TestClient,
    alice: dict[str, str],
    identity_provider: IdentityProvider,
    api_uow: UnitOfWork,
) -> None:
    """Its first response was lost, and the owner withdrew consent meanwhile."""
    client.patch(SETTINGS, json={"allow_cloud_processing": True}, headers=alice)
    import_id = uploaded(client, alice)
    external = ControlledExtractor(
        client, identity_provider.service_token(), inference_location="external"
    )
    external.claim()
    assert external.put_chunk(1).status_code == 201
    client.patch(SETTINGS, json={"allow_cloud_processing": False}, headers=alice)

    response = external.put_chunk(1)

    found = client.get(f"{IMPORTS}/{import_id}", headers=alice).json()
    assert (response.status_code, error_of(response)["reason"]) == (
        409,
        "cloud_processing_disabled",
    )
    assert (found["stage"], found["failure_reason"]) == (
        "failed",
        "cloud_processing_disabled",
    )


async def test_a_chunk_postgresql_cannot_store_is_refused(
    client: TestClient,
    alice: dict[str, str],
    claimed: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    body = recorded(CSV_BANK_A, "chunk-1")
    body["fragments"][0]["text"] = "Bank A\x00"
    body["fragments"][1]["row_start"] = 2_147_483_648

    response = claimed.put_chunk(1, body)

    assert refused_fields(response) == [
        (422, "fragments.0.text", "value_error"),
        (422, "fragments.1.row_start", "less_than_equal"),
    ]
    assert await saved_rows(api_uow, owner_of(client, alice), claimed.job_id()) == (
        0,
        0,
    )


async def test_an_unclassified_item_without_a_reason_is_refused(
    claimed: ControlledExtractor,
) -> None:
    body = recorded(CSV_BANK_A, "chunk-1")
    body["items"][1] = {
        "item_no": 2,
        "kind": "unclassified",
        "evidence": body["items"][1]["evidence"],
    }

    response = claimed.put_chunk(1, body)

    assert refused_fields(response) == [(422, "items.1.reason", "missing")]

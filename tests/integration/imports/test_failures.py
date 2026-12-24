"""``POST /jobs/{id}/fail``: the API classifies each reported failure, retries a
technical one with a backoff, checks the original itself before it blames it, and
answers a repeated report from what it stored
(docs/import-pipeline.md#jobs-leases-and-retries)."""

import asyncio
import hashlib
import io
import logging
import time
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, BinaryIO
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from src.auth.identity import ServiceCaller
from src.common.clock import FixedClock
from src.common.errors import LeaseLost, ObjectStoreUnavailable
from src.common.ids import OwnerId
from src.config import ApiSettings, JobSettings
from src.db.uow import UnitOfWork
from src.imports import jobs, repository
from src.imports.core.retries import (
    FailureReason,
    ImportFailureReason,
    RetryPolicy,
    exhausted_detail,
    permanent_detail,
)
from src.imports.internal_schemas import ClaimRequest, FailRequest
from src.imports.jobs import JobQueue, LeaseTerms
from src.imports.object_store import (
    ListedObject,
    OpenedObject,
    OriginalStore,
    PresignedUrl,
    StoredObject,
)
from src.imports.repository import StorageState
from src.imports.service import UNAVAILABLE_DETAIL
from src.imports.tables import import_attempts, import_jobs, job_leases
from src.logging import JsonFormatter
from support.contract import response_violations
from support.controlled_extractor import ControlledExtractor, extractor_info

if TYPE_CHECKING:
    from conftest import (
        IdentityProvider,
        MakeUser,
        OpenClient,
        OwnerStorage,
        UploadDirectly,
    )

pytestmark = pytest.mark.usefixtures("empty_queue")

IMPORTS = "/api/v1/imports"
ME = "/api/v1/auth/me"
FAIL = ("/jobs/{job_id}/fail", "post")
STATEMENT = b"date,amount\n2026-11-30,20.00\n"
START = datetime.fromisoformat("2026-12-01T09:00:00+00:00")
PERMANENT = [
    "unsupported_format",
    "xls_is_html",
    "password_protected",
    "corrupt_file",
    "empty_document",
    "no_text_after_ocr",
    "document_too_large",
    "model_refused",
]
TECHNICAL = [
    "model_unavailable",
    "model_rate_limited",
    "model_output_invalid",
    "original_download_failed",
    "extractor_resource_exhausted",
    "extractor_internal_error",
]


def uploaded(client: TestClient, headers: dict[str, str]) -> str:
    response = client.post(
        IMPORTS, files={"file": ("statement.csv", STATEMENT)}, headers=headers
    )
    assert response.status_code == 202, response.text
    import_id: str = response.json()["import_id"]
    return import_id


def owner_of(client: TestClient, headers: dict[str, str]) -> OwnerId:
    return OwnerId(UUID(client.get(ME, headers=headers).json()["id"]))


def import_of(client: TestClient, headers: dict[str, str], import_id: str) -> Any:
    return client.get(f"{IMPORTS}/{import_id}", headers=headers).json()


def lost(response: httpx2.Response) -> tuple[int, str, str | None]:
    error = response.json()["error"]
    return response.status_code, error["reason"], error.get("lease_status")


async def queue_state(
    uow: UnitOfWork, owner: OwnerId, job_id: str
) -> tuple[Any, list[Any], list[Any]]:
    """The job, its leases and its attempts, each oldest first."""
    async with uow.owner_transaction(owner) as session:
        job = (
            await session.execute(
                select(import_jobs).where(import_jobs.c.id == UUID(job_id))
            )
        ).one()
        leases = (
            await session.execute(
                select(job_leases)
                .where(job_leases.c.job_id == UUID(job_id))
                .order_by(job_leases.c.claimed_at, job_leases.c.id)
            )
        ).all()
        attempts = (
            await session.execute(
                select(import_attempts)
                .where(import_attempts.c.job_id == UUID(job_id))
                .order_by(import_attempts.c.attempt_no)
            )
        ).all()
    return job, list(leases), list(attempts)


class UnreachableStore:
    """The real store, except that every lookup fails as in an outage."""

    def __init__(self, store: OriginalStore) -> None:
        self._store = store

    async def put(self, key: str, file: BinaryIO, size: int, sha256: bytes) -> None:
        await self._store.put(key, file, size, sha256)

    async def open(self, key: str) -> OpenedObject | None:
        raise ObjectStoreUnavailable()

    async def head(self, key: str) -> StoredObject | None:
        raise ObjectStoreUnavailable()

    async def delete(self, key: str) -> None:
        await self._store.delete(key)

    def keys(self, prefix: str) -> AsyncIterator[ListedObject]:
        return self._store.keys(prefix)

    def presign_get(self, key: str, expires_in: timedelta) -> PresignedUrl:
        return self._store.presign_get(key, expires_in)


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def extractor(
    client: TestClient, identity_provider: IdentityProvider
) -> ControlledExtractor:
    return ControlledExtractor(client, identity_provider.service_token())


@pytest.mark.parametrize("reason", PERMANENT)
async def test_a_permanent_failure_fails_the_job_with_its_reason(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    api_uow: UnitOfWork,
    reason: str,
) -> None:
    import_id = uploaded(client, alice)
    extractor.claim()

    response = extractor.fail(reason)

    assert response.status_code == 200
    assert response_violations(*FAIL, response) == []
    assert response.json() == {
        "job_id": import_id,
        "outcome": "failed",
        "stage": "failed",
        "failure_reason": reason,
        "next_claim_at": None,
    }
    found = import_of(client, alice, import_id)
    assert (found["stage"], found["failure_reason"], found["failure_detail"]) == (
        "failed",
        reason,
        permanent_detail(FailureReason(reason)),
    )
    job, [lease], [attempt] = await queue_state(
        api_uow, owner_of(client, alice), import_id
    )
    assert (job.current_lease_id, lease.end_reason, attempt.status) == (
        None,
        "failed",
        "failed",
    )
    assert extractor.claim().status_code == 204


@pytest.mark.parametrize("reason", TECHNICAL)
async def test_a_technical_failure_queues_the_job_again_after_the_backoff(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    clock: FixedClock,
    api_uow: UnitOfWork,
    reason: str,
) -> None:
    """Saved chunks stay with the open attempt, for the retry to resume."""
    import_id = uploaded(client, alice)
    extractor.claim()
    extractor.heartbeat("extracting")

    response = extractor.fail(reason)

    assert response_violations(*FAIL, response) == []
    assert response.json() == {
        "job_id": import_id,
        "outcome": "requeued",
        "stage": "queued",
        "failure_reason": None,
        "next_claim_at": "2026-12-01T09:00:30Z",
    }
    assert import_of(client, alice, import_id)["stage"] == "queued"
    job, [lease], [attempt] = await queue_state(
        api_uow, owner_of(client, alice), import_id
    )
    assert (job.stage, job.technical_failures, job.last_failure_code) == (
        "queued",
        1,
        reason,
    )
    assert (lease.end_reason, attempt.status) == ("failed", "open")


def test_a_requeued_job_is_claimable_only_once_its_backoff_has_passed(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    clock: FixedClock,
) -> None:
    import_id = uploaded(client, alice)
    extractor.claim()
    extractor.fail("model_unavailable")

    clock.advance(timedelta(seconds=29))
    early = extractor.claim().status_code
    clock.advance(timedelta(seconds=1))
    claimed = extractor.claim()

    assert (early, claimed.status_code, claimed.json()["job_id"]) == (
        204,
        200,
        import_id,
    )


def test_the_backoff_doubles_with_each_consecutive_failure(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    clock: FixedClock,
) -> None:
    uploaded(client, alice)
    waits: list[timedelta] = []
    for _ in range(3):
        extractor.claim()
        next_claim_at = datetime.fromisoformat(
            extractor.fail("model_rate_limited").json()["next_claim_at"]
        )
        waits.append(next_claim_at - clock.now())
        clock.advance(waits[-1])

    assert waits == [timedelta(seconds=seconds) for seconds in (30, 60, 120)]


async def test_technical_failures_at_the_limit_fail_the_job(
    open_client: OpenClient,
    api_settings: ApiSettings,
    identity_provider: IdentityProvider,
    alice: dict[str, str],
    clock: FixedClock,
    api_uow: UnitOfWork,
) -> None:
    client = open_client(
        api_settings.model_copy(update={"jobs": JobSettings(max_technical_failures=2)})
    )
    extractor = ControlledExtractor(client, identity_provider.service_token())
    import_id = uploaded(client, alice)
    extractor.claim()
    first = extractor.fail("model_unavailable").json()
    clock.advance(timedelta(seconds=30))
    extractor.claim()

    last = extractor.fail("model_rate_limited")

    assert first["outcome"] == "requeued"
    assert response_violations(*FAIL, last) == []
    assert last.json() == {
        "job_id": import_id,
        "outcome": "failed",
        "stage": "failed",
        "failure_reason": "extraction_retries_exhausted",
        "next_claim_at": None,
    }
    found = import_of(client, alice, import_id)
    assert found["failure_detail"] == exhausted_detail("model_rate_limited")
    _, _, attempts = await queue_state(api_uow, owner_of(client, alice), import_id)
    assert [attempt.status for attempt in attempts] == ["failed"]


async def test_a_report_of_a_missing_original_that_is_there_counts_as_technical(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    owner_storage: OwnerStorage,
    api_uow: UnitOfWork,
) -> None:
    import_id = uploaded(client, alice)
    owner = owner_of(client, alice)
    extractor.claim()

    response = extractor.fail("original_not_found")

    assert response.json()["outcome"] == "requeued"
    job, _, _ = await queue_state(api_uow, owner, import_id)
    assert (job.technical_failures, job.last_failure_code) == (1, "original_not_found")
    file_id = await only_file(owner_storage, owner, import_id)
    assert (await owner_storage.files(owner))[file_id] == "stored"


async def test_a_missing_original_fails_every_open_import_of_its_file(
    client: TestClient,
    identity_provider: IdentityProvider,
    extractor: ControlledExtractor,
    owner_storage: OwnerStorage,
) -> None:
    """A new owner, whose two imports share the one file."""
    owner_headers = identity_provider.bearer()
    import_id = uploaded(client, owner_headers)
    reupload = uploaded(client, owner_headers)
    owner = owner_of(client, owner_headers)
    extractor.claim()
    [stored] = await owner_storage.objects(owner)
    await owner_storage.store.delete(stored.key)

    response = extractor.fail("original_not_found")

    assert response_violations(*FAIL, response) == []
    assert response.json() == {
        "job_id": import_id,
        "outcome": "failed",
        "stage": "failed",
        "failure_reason": "original_unavailable",
        "next_claim_at": None,
    }
    assert list((await owner_storage.files(owner)).values()) == ["missing"]
    assert [
        import_of(client, owner_headers, job)["failure_reason"]
        for job in (import_id, reupload)
    ] == ["original_unavailable", "original_unavailable"]
    download = client.get(f"{IMPORTS}/{import_id}/file", headers=owner_headers)
    assert download.status_code == 409


async def only_file(owner_storage: OwnerStorage, owner: OwnerId, job_id: str) -> UUID:
    [file_id] = [
        file_id
        for found, file_id, _ in await owner_storage.jobs(owner)
        if found == UUID(job_id)
    ]
    return file_id


async def test_a_checksum_mismatch_with_the_right_bytes_counts_as_technical(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    import_id = uploaded(client, alice)
    extractor.claim()

    response = extractor.fail("original_checksum_mismatch")

    assert response.json()["outcome"] == "requeued"
    job, _, _ = await queue_state(api_uow, owner_of(client, alice), import_id)
    assert job.last_failure_code == "original_checksum_mismatch"


async def test_a_checksum_mismatch_with_other_bytes_marks_the_file_corrupt(
    client: TestClient,
    identity_provider: IdentityProvider,
    extractor: ControlledExtractor,
    owner_storage: OwnerStorage,
) -> None:
    """Of the same size, so only a hash of the API's own download tells. A new owner
    holds only this file."""
    owner_headers = identity_provider.bearer()
    import_id = uploaded(client, owner_headers)
    owner = owner_of(client, owner_headers)
    [stored] = await owner_storage.objects(owner)
    other = bytes(reversed(STATEMENT))
    await owner_storage.store.put(
        stored.key, io.BytesIO(other), len(other), hashlib.sha256(other).digest()
    )
    extractor.claim()

    response = extractor.fail("original_checksum_mismatch")

    assert (response.json()["outcome"], response.json()["failure_reason"]) == (
        "failed",
        "original_unavailable",
    )
    assert list((await owner_storage.files(owner)).values()) == ["corrupt"]
    assert import_of(client, owner_headers, import_id)["stage"] == "failed"


@pytest.mark.parametrize("reason", ["original_not_found", "original_checksum_mismatch"])
async def test_with_the_store_unreachable_a_report_on_the_original_counts_as_technical(
    open_client: OpenClient,
    original_store: OriginalStore,
    identity_provider: IdentityProvider,
    alice: dict[str, str],
    api_uow: UnitOfWork,
    owner_storage: OwnerStorage,
    reason: str,
) -> None:
    """The API can't tell, so it neither blames the original nor refuses the report:
    a later attempt reports again once the store is back."""
    client = open_client(original_store=UnreachableStore(original_store))
    import_id = uploaded(client, alice)
    owner = owner_of(client, alice)
    extractor = ControlledExtractor(client, identity_provider.service_token())
    extractor.claim()

    response = extractor.fail(reason)

    assert response.json()["outcome"] == "requeued"
    job, _, _ = await queue_state(api_uow, owner, import_id)
    assert job.last_failure_code == reason
    file_id = await only_file(owner_storage, owner, import_id)
    assert (await owner_storage.files(owner))[file_id] == "stored"


async def test_a_repeated_fail_gets_the_stored_response_and_changes_nothing(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    """As after a lost response."""
    import_id = uploaded(client, alice)
    extractor.claim()
    first = extractor.fail("model_unavailable", detail_code="http_529")

    again = extractor.fail("model_unavailable", detail_code="http_529")

    assert (again.status_code, again.json()) == (200, first.json())
    assert again.headers["Idempotent-Replayed"] == "true"
    assert "Idempotent-Replayed" not in first.headers
    assert response_violations(*FAIL, again) == []
    job, _, _ = await queue_state(api_uow, owner_of(client, alice), import_id)
    assert job.technical_failures == 1


def test_a_repeated_fail_replays_even_after_another_extractor_took_the_job(
    client: TestClient,
    identity_provider: IdentityProvider,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    clock: FixedClock,
) -> None:
    uploaded(client, alice)
    extractor.claim()
    first = extractor.fail("model_unavailable")
    clock.advance(timedelta(seconds=30))
    second = ControlledExtractor(
        client, identity_provider.service_token(), instance_id="controlled-2"
    )
    assert second.claim().status_code == 200

    again = extractor.fail("model_unavailable")

    assert (again.status_code, again.json()) == (200, first.json())
    assert again.headers["Idempotent-Replayed"] == "true"


def fail_with(x: ControlledExtractor, body: dict[str, object]) -> httpx2.Response:
    assert x.claimed is not None
    return x.http.post(
        f"/internal/v1/jobs/{x.claimed['job_id']}/fail",
        json=body,
        headers=x.lease_headers(),
    )


def attempt_of(x: ControlledExtractor) -> str:
    assert x.claimed is not None
    attempt_id: str = x.claimed["attempt"]["attempt_id"]
    return attempt_id


DIFFERENT_ENDS: dict[str, Callable[[ControlledExtractor], httpx2.Response]] = {
    "other-reason": lambda x: x.fail("model_rate_limited"),
    "other-detail": lambda x: x.fail("model_unavailable", detail_code="http_503"),
    "release": lambda x: x.release(),
    # The same meaning, another body: the contract compares bodies as sent.
    "detail-left-out": lambda x: fail_with(
        x, {"attempt_id": attempt_of(x), "reason": "model_unavailable"}
    ),
    "attempt-in-capitals": lambda x: fail_with(
        x,
        {
            "attempt_id": attempt_of(x).upper(),
            "reason": "model_unavailable",
            "detail_code": None,
        },
    ),
}


@pytest.mark.parametrize(
    "different", DIFFERENT_ENDS.values(), ids=DIFFERENT_ENDS.keys()
)
def test_a_different_end_request_after_a_fail_gets_lease_lost(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    different: Callable[[ControlledExtractor], httpx2.Response],
) -> None:
    uploaded(client, alice)
    extractor.claim()
    extractor.fail("model_unavailable")

    response = different(extractor)

    assert lost(response) == (409, "lease_lost", "failed")


def test_a_repeated_release_gets_the_stored_response_and_a_fail_lease_lost(
    client: TestClient, alice: dict[str, str], extractor: ControlledExtractor
) -> None:
    uploaded(client, alice)
    extractor.claim()
    first = extractor.release()

    again = extractor.release()
    fail = extractor.fail("model_unavailable")

    assert (again.status_code, again.json()) == (200, first.json())
    assert again.headers["Idempotent-Replayed"] == "true"
    assert response_violations("/jobs/{job_id}/release", "post", again) == []
    assert lost(fail) == (409, "lease_lost", "released")


def test_a_failure_is_logged_with_its_reason_and_never_the_token(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import_id = uploaded(client, alice)
    claimed = extractor.claim().json()

    with caplog.at_level(logging.INFO, logger="src.imports"):
        extractor.fail("model_unavailable", detail_code="http_529")

    lines = "\n".join(JsonFormatter().format(record) for record in caplog.records)
    assert (claimed["lease"]["token"] in lines) is False
    assert [
        (
            str(getattr(record, "job_id", None)),
            getattr(record, "reason", None),
            getattr(record, "detail_code", None),
            getattr(record, "outcome", None),
        )
        for record in caplog.records
        if record.getMessage() == "job.failed"
    ] == [(import_id, "model_unavailable", "http_529", "requeued")]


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


async def test_a_report_on_a_missing_original_locks_its_file_before_its_job(
    api_engine: AsyncEngine,
    api_uow: UnitOfWork,
    original_store: OriginalStore,
    owner_storage: OwnerStorage,
    make_user: MakeUser,
    upload_directly: UploadDirectly,
    clock: FixedClock,
) -> None:
    """As a download or ``storage verify`` that marks the file does: the file, then
    its jobs. The report waits for the marking, which then fails its job, rather
    than holding the job the marking needs."""
    owner = await make_user("alice")
    import_id = await upload_directly(owner, STATEMENT)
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
    [stored] = await owner_storage.objects(owner)
    await original_store.delete(stored.key)
    async with api_uow.owner_transaction(owner) as session:
        found = await repository.find_import(session, import_id)
    assert found is not None
    sent: dict[str, object] = {
        "attempt_id": str(claimed.attempt.attempt_id),
        "reason": "original_not_found",
    }

    async with api_uow.owner_transaction(owner) as marking:
        assert await repository.change_file_state(
            marking, found.file, StorageState.MISSING
        )
        report = asyncio.create_task(
            jobs.report_failure(
                queue,
                claimed.lease.token,
                import_id,
                FailRequest.model_validate(sent),
                sent,
            )
        )
        await until_a_transaction_waits_for_a_lock(api_engine)
        await repository.fail_open_jobs(
            marking,
            found.file.id,
            ImportFailureReason.ORIGINAL_UNAVAILABLE,
            UNAVAILABLE_DETAIL,
        )

    with pytest.raises(LeaseLost) as refusal:
        await report
    assert refusal.value.lease_status == "failed"

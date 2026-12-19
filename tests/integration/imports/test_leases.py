"""Leases: only the holder of a job's current, live lease acts on the job. A
heartbeat renews it, the next claim takes over an expired one, and a stale holder
is refused (docs/import-pipeline.md#jobs-leases-and-retries).

Time moves on the ``FixedClock``, never by sleeping.
"""

import secrets
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from src.common.clock import FixedClock
from src.common.ids import OwnerId, new_id
from src.config import ApiSettings, JobSettings
from src.db.uow import UnitOfWork
from src.imports.core.retries import exhausted_detail
from src.imports.tables import import_attempts, import_jobs, job_leases
from support.contract import response_violations
from support.controlled_extractor import ControlledExtractor

if TYPE_CHECKING:
    from conftest import IdentityProvider, OpenClient

pytestmark = pytest.mark.usefixtures("empty_queue")

IMPORTS = "/api/v1/imports"
ME = "/api/v1/auth/me"
JOBS = "/internal/v1/jobs"
STATEMENT = b"date,amount\n2026-11-30,20.00\n"
START = datetime.fromisoformat("2026-12-01T09:00:00+00:00")
LEASE = timedelta(seconds=120)
PAST_THE_LEASE = LEASE + timedelta(seconds=1)

type JobRequest = Callable[[ControlledExtractor], httpx2.Response]

# Every job-scoped request of this step, with its operation in the contract.
JOB_REQUESTS: dict[str, tuple[JobRequest, str, str]] = {
    "heartbeat": (lambda x: x.heartbeat(), "/jobs/{job_id}/heartbeat", "post"),
    "download-url": (lambda x: x.renew_url(), "/jobs/{job_id}/download-url", "post"),
    "context": (lambda x: x.context(), "/jobs/{job_id}/context", "get"),
    "fail": (
        lambda x: x.fail("model_unavailable"),
        "/jobs/{job_id}/fail",
        "post",
    ),
    "release": (lambda x: x.release(), "/jobs/{job_id}/release", "post"),
}


def uploaded(client: TestClient, headers: dict[str, str]) -> str:
    response = client.post(
        IMPORTS, files={"file": ("statement.csv", STATEMENT)}, headers=headers
    )
    assert response.status_code == 202, response.text
    import_id: str = response.json()["import_id"]
    return import_id


def owner_of(client: TestClient, headers: dict[str, str]) -> OwnerId:
    return OwnerId(UUID(client.get(ME, headers=headers).json()["id"]))


def stage_of(client: TestClient, headers: dict[str, str], import_id: str) -> Any:
    return client.get(f"{IMPORTS}/{import_id}", headers=headers).json()["stage"]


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


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def extractor(
    client: TestClient, identity_provider: IdentityProvider
) -> ControlledExtractor:
    return ControlledExtractor(client, identity_provider.service_token())


@pytest.fixture
def second_extractor(
    client: TestClient, identity_provider: IdentityProvider
) -> ControlledExtractor:
    return ControlledExtractor(
        client, identity_provider.service_token(), instance_id="controlled-2"
    )


def test_a_heartbeat_extends_the_lease_from_now(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    clock: FixedClock,
) -> None:
    uploaded(client, alice)
    extractor.claim()
    clock.advance(timedelta(seconds=100))

    first = extractor.heartbeat()
    clock.advance(timedelta(seconds=100))
    second = extractor.heartbeat()

    assert (first.status_code, second.status_code) == (200, 200)
    assert response_violations("/jobs/{job_id}/heartbeat", "post", first) == []
    assert datetime.fromisoformat(first.json()["lease_expires_at"]) == (
        START + timedelta(seconds=220)
    )
    assert datetime.fromisoformat(second.json()["lease_expires_at"]) == (
        START + timedelta(seconds=320)
    )


def test_a_heartbeats_phase_moves_the_stage_forward_and_never_back(
    client: TestClient, alice: dict[str, str], extractor: ControlledExtractor
) -> None:
    import_id = uploaded(client, alice)
    extractor.claim()

    stages: list[str] = []
    for phase in ("extracting", "reading", "checking", "extracting"):
        assert extractor.heartbeat(phase, chunks_total=3).status_code == 200
        stages.append(stage_of(client, alice, import_id))

    assert stages == ["extracting", "extracting", "checking", "checking"]


@pytest.mark.parametrize(
    ("send", "path", "method"), JOB_REQUESTS.values(), ids=JOB_REQUESTS.keys()
)
async def test_after_expiry_every_request_gets_lease_lost_expired(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    clock: FixedClock,
    api_uow: UnitOfWork,
    send: JobRequest,
    path: str,
    method: str,
) -> None:
    """At ``expires_at`` exactly: the API accepts a lease only before it."""
    import_id = uploaded(client, alice)
    extractor.claim()
    clock.advance(LEASE)

    response = send(extractor)

    assert lost(response) == (409, "lease_lost", "expired")
    assert response_violations(path, method, response) == []
    job, [lease], _ = await queue_state(api_uow, owner_of(client, alice), import_id)
    assert (job.stage, job.technical_failures, lease.ended_at) == ("reading", 0, None)


@pytest.mark.parametrize(
    ("send", "path", "method"), JOB_REQUESTS.values(), ids=JOB_REQUESTS.keys()
)
def test_after_a_takeover_the_first_holder_is_superseded(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    second_extractor: ControlledExtractor,
    clock: FixedClock,
    send: JobRequest,
    path: str,
    method: str,
) -> None:
    import_id = uploaded(client, alice)
    extractor.claim()
    clock.advance(PAST_THE_LEASE)
    taken_over = second_extractor.claim()

    response = send(extractor)

    assert (taken_over.status_code, taken_over.json()["job_id"]) == (200, import_id)
    assert lost(response) == (409, "lease_lost", "superseded")
    assert response_violations(path, method, response) == []
    assert second_extractor.heartbeat().status_code == 200


async def test_a_takeover_ends_the_expired_lease_and_resumes_the_attempt(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    second_extractor: ControlledExtractor,
    clock: FixedClock,
    api_uow: UnitOfWork,
) -> None:
    """The same versions go on with the open attempt (test_resume.py). It saved no
    chunk, so nothing is resumed."""
    import_id = uploaded(client, alice)
    extractor.claim()
    clock.advance(PAST_THE_LEASE)

    claimed = second_extractor.claim().json()

    job, [expired, current], [attempt] = await queue_state(
        api_uow, owner_of(client, alice), import_id
    )
    assert (expired.end_reason, expired.ended_at) == ("expired", START + PAST_THE_LEASE)
    assert (current.holder, current.ended_at) == ("controlled-2", None)
    assert (job.current_lease_id, job.stage) == (current.id, "reading")
    assert (current.attempt_id, attempt.status) == (attempt.id, "open")
    assert claimed["attempt"] == {
        "attempt_id": str(attempt.id),
        "attempt_no": 1,
        "resumed": False,
    }


async def test_an_expired_lease_that_saved_nothing_counts_one_technical_failure(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    second_extractor: ControlledExtractor,
    clock: FixedClock,
    api_uow: UnitOfWork,
) -> None:
    import_id = uploaded(client, alice)
    extractor.claim()
    clock.advance(PAST_THE_LEASE)

    second_extractor.claim()

    job, _, _ = await queue_state(api_uow, owner_of(client, alice), import_id)
    assert (job.technical_failures, job.last_failure_code) == (1, "lease_expired")


async def test_an_expired_lease_that_saved_a_chunk_counts_none(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    second_extractor: ControlledExtractor,
    clock: FixedClock,
    api_uow: UnitOfWork,
) -> None:
    """Chunks arrive with step 3.5: here the lease is marked as one would mark it."""
    import_id = uploaded(client, alice)
    owner = owner_of(client, alice)
    extractor.claim()
    async with api_uow.owner_transaction(owner) as session:
        await session.execute(
            update(job_leases)
            .where(job_leases.c.job_id == UUID(import_id))
            .values(progressed=True)
        )
    clock.advance(PAST_THE_LEASE)

    taken_over = second_extractor.claim()

    job, _, _ = await queue_state(api_uow, owner, import_id)
    assert taken_over.status_code == 200
    assert (job.technical_failures, job.last_failure_code) == (0, None)


async def test_a_lost_claim_response_costs_one_technical_failure_after_expiry(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    clock: FixedClock,
    api_uow: UnitOfWork,
) -> None:
    """The lease nobody received holds the job until it expires."""
    import_id = uploaded(client, alice)
    extractor.claim()
    extractor.claimed = None

    while_leased = extractor.claim()
    clock.advance(PAST_THE_LEASE)
    after_expiry = extractor.claim()

    job, _, _ = await queue_state(api_uow, owner_of(client, alice), import_id)
    assert (while_leased.status_code, after_expiry.status_code) == (204, 200)
    assert job.technical_failures == 1


async def test_a_job_whose_leases_keep_expiring_fails_at_the_limit(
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
    claims: list[int] = []
    for _ in range(3):
        claims.append(extractor.claim().status_code)
        clock.advance(PAST_THE_LEASE)

    found = client.get(f"{IMPORTS}/{import_id}", headers=alice).json()
    job, leases, attempts = await queue_state(
        api_uow, owner_of(client, alice), import_id
    )
    assert claims == [200, 200, 204]
    assert (found["stage"], found["failure_reason"], found["failure_detail"]) == (
        "failed",
        "extraction_retries_exhausted",
        exhausted_detail("lease_expired"),
    )
    assert (job.technical_failures, job.current_lease_id) == (2, None)
    assert [lease.end_reason for lease in leases] == ["expired", "expired"]
    assert [attempt.status for attempt in attempts] == ["failed"]


async def test_a_release_makes_the_job_claimable_at_once_and_counts_nothing(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    second_extractor: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    import_id = uploaded(client, alice)
    extractor.claim()
    extractor.heartbeat("extracting")

    released = extractor.release()
    stage = stage_of(client, alice, import_id)
    claimed = second_extractor.claim()

    job, [ended, _], _ = await queue_state(api_uow, owner_of(client, alice), import_id)
    assert released.status_code == 200
    assert response_violations("/jobs/{job_id}/release", "post", released) == []
    assert released.json() == {"job_id": import_id, "stage": "queued"}
    assert stage == "queued"
    assert (claimed.status_code, claimed.json()["job_id"]) == (200, import_id)
    assert (job.technical_failures, ended.end_reason) == (0, "released")


def test_a_released_lease_is_refused_as_released(
    client: TestClient, alice: dict[str, str], extractor: ControlledExtractor
) -> None:
    uploaded(client, alice)
    extractor.claim()
    extractor.release()

    response = extractor.heartbeat()

    assert lost(response) == (409, "lease_lost", "released")


def test_a_body_that_names_another_attempt_gets_attempt_mismatch(
    client: TestClient, alice: dict[str, str], extractor: ControlledExtractor
) -> None:
    import_id = uploaded(client, alice)
    extractor.claim()

    response = client.post(
        f"{JOBS}/{import_id}/heartbeat",
        json={"attempt_id": str(new_id()), "phase": "reading"},
        headers=extractor.lease_headers(),
    )

    assert lost(response) == (409, "attempt_mismatch", None)
    assert response_violations("/jobs/{job_id}/heartbeat", "post", response) == []


def test_a_token_of_another_job_changes_neither_job(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    second_extractor: ControlledExtractor,
) -> None:
    uploaded(client, alice)
    other_job = uploaded(client, alice)
    extractor.claim()
    second_extractor.claim()
    assert second_extractor.claimed is not None
    assert second_extractor.claimed["job_id"] == other_job

    response = client.post(
        f"{JOBS}/{other_job}/release",
        json={"attempt_id": second_extractor.claimed["attempt"]["attempt_id"]},
        headers=extractor.lease_headers(),
    )

    assert lost(response) == (409, "lease_lost", "superseded")
    assert extractor.heartbeat().status_code == 200
    assert second_extractor.heartbeat().status_code == 200


def test_an_unknown_token_gets_lease_lost(
    client: TestClient, alice: dict[str, str], extractor: ControlledExtractor
) -> None:
    import_id = uploaded(client, alice)
    extractor.claim()
    headers = {**extractor.lease_headers(), "Lease-Token": secrets.token_urlsafe(32)}

    response = client.get(f"{JOBS}/{import_id}/context", headers=headers)

    assert lost(response) == (409, "lease_lost", "superseded")


@pytest.mark.parametrize("token", [None, "short", "a" * 42 + "=", "a" * 44], ids=str)
def test_a_missing_or_malformed_lease_token_gets_422(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    token: str | None,
) -> None:
    import_id = uploaded(client, alice)
    extractor.claim()
    headers = extractor.headers()
    if token is not None:
        headers["Lease-Token"] = token

    response = client.get(f"{JOBS}/{import_id}/context", headers=headers)

    expected = "missing" if token is None else "string_pattern_mismatch"
    assert (response.status_code, response.json()["error"]["fields"]) == (
        422,
        [{"path": "Lease-Token", "reason": expected}],
    )


def test_a_job_whose_lease_expired_is_shown_and_listed_as_queued(
    client: TestClient,
    identity_provider: IdentityProvider,
    extractor: ControlledExtractor,
    clock: FixedClock,
) -> None:
    """A new owner, whose only import this is."""
    owner = identity_provider.bearer()
    import_id = uploaded(client, owner)
    extractor.claim()
    extractor.heartbeat("extracting")

    def listed(stage: str) -> list[str]:
        page = client.get(IMPORTS, params={"stage": stage}, headers=owner).json()
        return [item["id"] for item in page["items"]]

    while_leased = (stage_of(client, owner, import_id), listed("extracting"))
    clock.advance(LEASE)
    expired = (stage_of(client, owner, import_id), listed("extracting"))

    assert while_leased == ("extracting", [import_id])
    assert expired == ("queued", [])
    assert listed("queued") == [import_id]


def test_a_renewal_keeps_the_duration_the_lease_was_granted(
    client: TestClient,
    open_client: OpenClient,
    api_settings: ApiSettings,
    identity_provider: IdentityProvider,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    clock: FixedClock,
) -> None:
    """The extractor schedules its heartbeats from the claim's duration, so an API
    restarted with a shorter one must not cut its lease short."""
    uploaded(client, alice)
    extractor.claim()
    restarted = open_client(
        api_settings.model_copy(update={"jobs": JobSettings(lease_seconds=10)})
    )
    clock.advance(timedelta(seconds=40))

    renewed = ControlledExtractor(
        restarted, identity_provider.service_token(), claimed=extractor.claimed
    ).heartbeat()

    assert datetime.fromisoformat(renewed.json()["lease_expires_at"]) == (
        START + timedelta(seconds=160)
    )


def job_events(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str, str]]:
    return [
        (
            record.getMessage(),
            str(getattr(record, "job_id", None)),
            str(getattr(record, "lease_id", None)),
        )
        for record in caplog.records
        if record.getMessage() in {"job.lease_expired", "job.failed"}
    ]


async def test_a_takeover_logs_the_expired_lease_once(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    second_extractor: ControlledExtractor,
    clock: FixedClock,
    api_uow: UnitOfWork,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When the claim ends it, not at each stale request before."""
    import_id = uploaded(client, alice)
    extractor.claim()
    clock.advance(PAST_THE_LEASE)

    with caplog.at_level("INFO", logger="src.imports"):
        extractor.heartbeat()
        extractor.heartbeat()
        second_extractor.claim()

    _, [expired, _], _ = await queue_state(api_uow, owner_of(client, alice), import_id)
    assert job_events(caplog) == [("job.lease_expired", import_id, str(expired.id))]


async def test_a_job_the_claim_fails_at_the_limit_is_logged_as_failed(
    open_client: OpenClient,
    api_settings: ApiSettings,
    identity_provider: IdentityProvider,
    alice: dict[str, str],
    clock: FixedClock,
    api_uow: UnitOfWork,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = open_client(
        api_settings.model_copy(update={"jobs": JobSettings(max_technical_failures=1)})
    )
    extractor = ControlledExtractor(client, identity_provider.service_token())
    import_id = uploaded(client, alice)
    extractor.claim()
    clock.advance(PAST_THE_LEASE)

    with caplog.at_level("INFO", logger="src.imports"):
        assert extractor.claim().status_code == 204

    _, [expired], _ = await queue_state(api_uow, owner_of(client, alice), import_id)
    lease_id = str(expired.id)
    assert job_events(caplog) == [
        ("job.lease_expired", import_id, lease_id),
        ("job.failed", import_id, lease_id),
    ]

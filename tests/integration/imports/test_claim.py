"""``POST /internal/v1/jobs/claim``: the oldest queued job, leased once, with a
presigned URL that never outlives the lease
(docs/import-pipeline.md#jobs-leases-and-retries).

An assertion compares values taken out of a URL, never the URL: a failing assert
prints what it compares, and a presigned URL is a credential.
"""

import hashlib
import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import botocore.auth
import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.app import create_app
from src.auth.identity import ServiceCaller
from src.catalog.tables import owner_settings
from src.common.clock import FixedClock
from src.common.errors import OriginalUnavailable
from src.common.ids import OwnerId
from src.config import ApiSettings, JobSettings, ObjectStoreSettings
from src.db.errors import sqlstate
from src.db.uow import UnitOfWork
from src.imports import jobs, repository, service
from src.imports.core.checkpoints import ExtractorVersions
from src.imports.core.retries import ImportFailureReason, RetryPolicy
from src.imports.internal_schemas import ClaimRequest
from src.imports.jobs import JobQueue, LeaseTerms
from src.imports.object_store import OriginalStore, PresignedUrl, S3OriginalStore
from src.imports.repository import Attempt, LeasedJob
from src.imports.tables import import_attempts, import_jobs, job_leases
from src.logging import JsonFormatter
from support.contract import VERSION_HEADER, response_violations
from support.controlled_extractor import (
    ControlledExtractor,
    OriginalRefused,
    extractor_info,
)

if TYPE_CHECKING:
    from conftest import (
        CheckReasons,
        IdentityProvider,
        MakeUser,
        OpenClient,
        OwnerStorage,
        UploadDirectly,
    )

pytestmark = pytest.mark.usefixtures("empty_queue")

IMPORTS = "/api/v1/imports"
ME = "/api/v1/auth/me"
CLAIM = "/internal/v1/jobs/claim"
STATEMENT = b"date,amount\n2026-11-30,20.00\n"
START = datetime.fromisoformat("2026-12-01T09:00:00+00:00")
# asyncpg's limit on the arguments of one statement.
ASYNCPG_MAX_ARGUMENTS = 32_767
TERMS = LeaseTerms(lease=timedelta(seconds=120), presign_limit=timedelta(seconds=300))
RETRIES = RetryPolicy(max_technical_failures=5, base_seconds=30, max_seconds=3600)
EXTRACTOR = ServiceCaller(client_id="portled-doc-extractor")
LIMITS = {
    "chunk_request_bytes": 2_097_152,
    "other_request_bytes": 65_536,
    "fragments_per_chunk": 2000,
    "items_per_chunk": 500,
    "fragment_text_chars": 4000,
    "excerpt_chars": 1000,
    "evidence_per_item": 10,
    "chunks_per_attempt": 1000,
}


def uploaded(
    client: TestClient,
    headers: dict[str, str],
    content: bytes = STATEMENT,
    language: str | None = None,
) -> str:
    response = client.post(
        IMPORTS,
        files={"file": ("statement.csv", content)},
        data={} if language is None else {"language": language},
        headers=headers,
    )
    assert response.status_code == 202, response.text
    import_id: str = response.json()["import_id"]
    return import_id


def owner_of(client: TestClient, headers: dict[str, str]) -> OwnerId:
    return OwnerId(UUID(client.get(ME, headers=headers).json()["id"]))


def stage_of(client: TestClient, headers: dict[str, str], import_id: str) -> Any:
    return client.get(f"{IMPORTS}/{import_id}", headers=headers).json()["stage"]


def contract_errors(response: httpx2.Response) -> list[str]:
    return response_violations("/jobs/claim", "post", response)


def reason(response: httpx2.Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["reason"]


def signed_for(claimed: dict[str, Any]) -> tuple[str, int]:
    """Where the URL points and for how long, not the URL itself."""
    url = urlsplit(str(claimed["document"]["download"]["url"]))
    [expires] = parse_qs(url.query)["X-Amz-Expires"]
    return url.netloc, int(expires)


def url_expiry(claimed: dict[str, Any]) -> datetime:
    """When the store stops taking the URL: its signature's date plus its life."""
    query = parse_qs(urlsplit(str(claimed["document"]["download"]["url"])).query)
    [signed_at] = query["X-Amz-Date"]
    [seconds] = query["X-Amz-Expires"]
    return datetime.strptime(signed_at, "%Y%m%dT%H%M%S%z") + timedelta(
        seconds=int(seconds)
    )


def reported_url_expiry(claimed: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(claimed["document"]["download"]["expires_at"])


def signature_of(claimed: dict[str, Any]) -> str:
    url = urlsplit(str(claimed["document"]["download"]["url"]))
    [signature] = parse_qs(url.query)["X-Amz-Signature"]
    return signature


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def extractor(
    client: TestClient, identity_provider: IdentityProvider
) -> ControlledExtractor:
    return ControlledExtractor(client, identity_provider.service_token())


def test_an_empty_queue_gets_204(extractor: ControlledExtractor) -> None:
    response = extractor.claim()

    assert response.status_code == 204
    assert response.headers[VERSION_HEADER] == "1.1"
    assert contract_errors(response) == []


def test_a_claim_returns_the_queued_job_with_its_lease_and_an_empty_checkpoint(
    client: TestClient, alice: dict[str, str], extractor: ControlledExtractor
) -> None:
    import_id = uploaded(client, alice, language="en")

    response = extractor.claim()

    assert response.status_code == 200
    assert contract_errors(response) == []
    assert response.headers[VERSION_HEADER] == "1.1"
    claimed = response.json()
    assert (claimed["job_id"], claimed["job_type"]) == (
        import_id,
        "document_extraction",
    )
    assert (claimed["attempt"]["attempt_no"], claimed["attempt"]["resumed"]) == (
        1,
        False,
    )
    lease = claimed["lease"]
    assert (lease["duration_seconds"], lease["heartbeat_interval_seconds"]) == (120, 40)
    assert datetime.fromisoformat(lease["expires_at"]) == START + timedelta(seconds=120)
    document = claimed["document"]
    assert (document["sha256"], document["size_bytes"], document["language_hint"]) == (
        hashlib.sha256(STATEMENT).hexdigest(),
        len(STATEMENT),
        "en",
    )
    assert claimed["processing"] == {"external_inference_allowed": False}
    assert claimed["checkpoint"] == {
        "next_chunk_no": 1,
        "completed_chunks": [],
        "carry_in": None,
    }
    assert claimed["limits"] == LIMITS
    assert stage_of(client, alice, import_id) == "reading"


async def test_the_lease_keeps_only_the_tokens_sha256(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    import_id = UUID(uploaded(client, alice))
    owner = owner_of(client, alice)

    claimed = extractor.claim().json()

    token: str = claimed["lease"]["token"]
    attempt_id = UUID(claimed["attempt"]["attempt_id"])
    async with api_uow.owner_transaction(owner) as session:
        [lease] = (
            await session.execute(
                select(job_leases).where(job_leases.c.job_id == import_id)
            )
        ).all()
        [attempt] = (
            await session.execute(
                select(import_attempts).where(import_attempts.c.job_id == import_id)
            )
        ).all()
        job = (
            await session.execute(
                select(import_jobs).where(import_jobs.c.id == import_id)
            )
        ).one()
    assert lease.token_sha256 == hashlib.sha256(token.encode("ascii")).digest()
    assert all(value not in (token, token.encode("ascii")) for value in lease)
    assert (lease.holder, lease.attempt_id, lease.ended_at) == (
        "controlled-1",
        attempt_id,
        None,
    )
    assert (lease.claimed_at, lease.expires_at) == (
        START,
        START + timedelta(seconds=120),
    )
    assert (attempt.id, attempt.attempt_no, attempt.status, attempt.file_id) == (
        attempt_id,
        1,
        "open",
        job.file_id,
    )
    assert (job.current_lease_id, job.current_attempt_id) == (lease.id, attempt_id)


def test_the_url_reads_the_original_from_the_store(
    client: TestClient, alice: dict[str, str], extractor: ControlledExtractor
) -> None:
    uploaded(client, alice)
    extractor.claim()

    assert extractor.download() == STATEMENT


@pytest.mark.parametrize(
    ("presign_seconds", "lease_seconds", "url_seconds"),
    [(300, 120, 119), (60, 120, 60), (300, 30, 29)],
    ids=["lease-shorter", "presign-limit-shorter", "short-lease"],
)
def test_the_url_expires_with_the_lease_at_the_latest(
    open_client: OpenClient,
    api_settings: ApiSettings,
    identity_provider: IdentityProvider,
    alice: dict[str, str],
    presign_seconds: int,
    lease_seconds: int,
    url_seconds: int,
) -> None:
    """A second short of the lease: SigV4 dates a signature to the second."""
    store = api_settings.object_store.model_copy(
        update={"presign_seconds": presign_seconds}
    )
    client = open_client(
        api_settings.model_copy(
            update={
                "object_store": store,
                "jobs": JobSettings(lease_seconds=lease_seconds),
            }
        )
    )
    uploaded(client, alice)

    claimed = ControlledExtractor(client, identity_provider.service_token()).claim()

    body = claimed.json()
    assert signed_for(body)[1] == url_seconds
    assert reported_url_expiry(body) == url_expiry(body)
    assert datetime.fromisoformat(body["lease"]["expires_at"]) == START + timedelta(
        seconds=lease_seconds
    )


def test_a_url_whose_lease_has_run_out_is_refused_by_the_store(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Signed a lease and a second ago, so the store's clock decides at once."""
    uploaded(client, alice)
    signed_at = datetime.now(START.tzinfo) - timedelta(seconds=121)
    monkeypatch.setattr(botocore.auth, "get_current_datetime", lambda: signed_at)
    extractor.claim()
    monkeypatch.undo()

    with pytest.raises(OriginalRefused) as refusal:
        extractor.download()

    assert refusal.value.status_code in {400, 403}


def test_the_url_is_signed_for_the_presign_endpoint(
    open_client: OpenClient,
    api_settings: ApiSettings,
    identity_provider: IdentityProvider,
    alice: dict[str, str],
) -> None:
    """The store as the extractor's PC sees it. Signing needs no call to it, so it
    needn't answer there."""
    store = api_settings.object_store.model_copy(
        update={"presign_endpoint_url": "https://store.extractor.example:9443"}
    )
    client = open_client(api_settings.model_copy(update={"object_store": store}))
    uploaded(client, alice)
    extractor = ControlledExtractor(client, identity_provider.service_token())

    extractor.claim()

    assert extractor.claimed is not None
    assert signed_for(extractor.claimed)[0] == "store.extractor.example:9443"


def slow_by(monkeypatch: pytest.MonkeyPatch, clock: FixedClock, by: timedelta) -> None:
    """The claim's owner transaction takes ``by``, on the API's clock."""
    start_attempt = repository.resume_or_start_attempt

    async def slowly(
        session: AsyncSession,
        owner: OwnerId,
        job_id: UUID,
        file_id: UUID,
        lease_id: UUID,
        started_at: datetime,
        versions: ExtractorVersions,
    ) -> Attempt:
        attempt = await start_attempt(
            session, owner, job_id, file_id, lease_id, started_at, versions
        )
        clock.advance(by)
        return attempt

    monkeypatch.setattr(repository, "resume_or_start_attempt", slowly)


def test_the_url_lives_only_for_what_is_left_of_the_lease_when_it_is_signed(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uploaded(client, alice)
    slow_by(monkeypatch, clock, timedelta(seconds=3))

    claimed = extractor.claim().json()

    lease_ends = datetime.fromisoformat(claimed["lease"]["expires_at"])
    assert lease_ends == START + timedelta(seconds=120)
    assert signed_for(claimed)[1] == 116
    assert reported_url_expiry(claimed) == url_expiry(claimed)


def test_a_claim_too_slow_to_sign_before_its_lease_ends_gets_204(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No URL that would outlive the lease, however short."""
    import_id = uploaded(client, alice)
    slow_by(monkeypatch, clock, timedelta(seconds=119, milliseconds=500))

    with caplog.at_level("INFO", logger="src.imports"):
        response = extractor.claim()

    assert response.status_code == 204
    assert [
        (record.getMessage(), str(getattr(record, "job_id", None)))
        for record in caplog.records
        if record.getMessage().startswith("job.")
    ] == [("job.lease_expired", import_id)]


def test_by_the_stores_clock_the_url_expires_before_the_lease(
    api_settings: ApiSettings,
    identity_provider: IdentityProvider,
    check_reasons: CheckReasons,
) -> None:
    """The API's clock is the system's here, as in production, so the lease's end
    and the signature's date can be compared."""
    with (
        check_reasons(create_app(api_settings)) as app,
        TestClient(app, base_url=api_settings.public_url) as client,
    ):
        uploaded(client, identity_provider.bearer("alice"))
        claimed = ControlledExtractor(client, identity_provider.service_token())
        body = claimed.claim().json()

    assert url_expiry(body) <= datetime.fromisoformat(body["lease"]["expires_at"])
    assert reported_url_expiry(body) == url_expiry(body)


@pytest.mark.parametrize("inference_location", ["local", "external"])
async def test_a_job_whose_original_is_lost_between_the_claims_steps_is_skipped(
    api_uow: UnitOfWork,
    original_store: OriginalStore,
    owner_storage: OwnerStorage,
    make_user: MakeUser,
    upload_directly: UploadDirectly,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
    inference_location: str,
) -> None:
    """A download finds the original gone after the job is leased and before the
    claim works in its owner: the job keeps its failure, and gets no attempt."""
    owner = await make_user("alice")
    job_id = await upload_directly(owner, STATEMENT)
    [stored] = await owner_storage.objects(owner)
    await original_store.delete(stored.key)
    lock_leased_job = repository.lock_leased_job

    async def lose_the_original_first(
        session: AsyncSession, job: UUID, lease: UUID
    ) -> LeasedJob | None:
        with pytest.raises(OriginalUnavailable):
            await service.original(api_uow, original_store, owner, job)
        return await lock_leased_job(session, job, lease)

    monkeypatch.setattr(repository, "lock_leased_job", lose_the_original_first)
    request = ClaimRequest.model_validate(
        claim_body(inference_location=inference_location)
    )

    claimed = await jobs.claim(
        JobQueue(api_uow, original_store, clock, TERMS, RETRIES), EXTRACTOR, request
    )

    assert claimed is None
    job, lease, attempts = await queue_rows(api_uow, owner, job_id)
    assert (job.stage, job.failure_reason, job.current_lease_id) == (
        "failed",
        "original_unavailable",
        None,
    )
    assert (lease.end_reason, lease.ended_at is not None) == ("failed", True)
    assert attempts == []


async def queue_rows(
    uow: UnitOfWork, owner: OwnerId, job_id: UUID
) -> tuple[Any, Any, list[Any]]:
    """The job, its one lease and its attempts, as the owner sees them."""
    async with uow.owner_transaction(owner) as session:
        job = (
            await session.execute(select(import_jobs).where(import_jobs.c.id == job_id))
        ).one()
        lease = (
            await session.execute(
                select(job_leases).where(job_leases.c.job_id == job_id)
            )
        ).one()
        attempts = (
            await session.execute(
                select(import_attempts).where(import_attempts.c.job_id == job_id)
            )
        ).all()
    return job, lease, list(attempts)


async def test_an_original_found_missing_ends_the_lease_and_the_attempt_of_its_job(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    owner_storage: OwnerStorage,
    api_uow: UnitOfWork,
) -> None:
    """So no extractor goes on with a failed job."""
    import_id = uploaded(client, alice)
    owner = owner_of(client, alice)
    extractor.claim()
    [stored] = await owner_storage.objects(owner)
    await owner_storage.store.delete(stored.key)

    download = client.get(f"{IMPORTS}/{import_id}/file", headers=alice)

    assert reason(download) == (409, "original_unavailable")
    job, lease, [attempt] = await queue_rows(api_uow, owner, UUID(import_id))
    assert (job.stage, job.current_lease_id) == ("failed", None)
    assert (lease.end_reason, lease.ended_at is not None) == ("failed", True)
    assert attempt.status == "failed"


def test_a_second_claim_gets_204_while_the_lease_is_live(
    client: TestClient, alice: dict[str, str], extractor: ControlledExtractor
) -> None:
    uploaded(client, alice)
    first = extractor.claim()

    second = extractor.claim()

    assert (first.status_code, second.status_code) == (200, 204)


def claim_with(
    client: TestClient,
    identity_provider: IdentityProvider,
    body: dict[str, Any],
    version: str | None = "1.0",
    query: str = "",
) -> httpx2.Response:
    headers = {"Authorization": f"Bearer {identity_provider.service_token()}"}
    if version is not None:
        headers[VERSION_HEADER] = version
    return client.post(f"{CLAIM}{query}", json=body, headers=headers)


def claim_body(**extractor: object) -> dict[str, Any]:
    return {
        "job_types": ["document_extraction"],
        "extractor": {**extractor_info("controlled-1", "local"), **extractor},
    }


@pytest.mark.parametrize("version", ["1.2", "1.10", "1.9999"])
def test_a_newer_contract_version_gets_400(
    client: TestClient, identity_provider: IdentityProvider, version: str
) -> None:
    response = claim_with(client, identity_provider, claim_body(), version)

    assert reason(response) == (400, "unsupported_contract_version")
    assert response.headers[VERSION_HEADER] == "1.1"
    assert contract_errors(response) == []


@pytest.mark.parametrize("version", ["1.0", "1.1"])
def test_every_contract_version_up_to_the_apis_is_accepted(
    client: TestClient, identity_provider: IdentityProvider, version: str
) -> None:
    response = claim_with(client, identity_provider, claim_body(), version)

    assert response.status_code == 204
    assert response.headers[VERSION_HEADER] == "1.1"


def fields_of(response: httpx2.Response) -> list[tuple[str, str]]:
    return [
        (field["path"], field["reason"]) for field in response.json()["error"]["fields"]
    ]


@pytest.mark.parametrize(
    ("version", "field_reason"),
    [
        (None, "missing"),
        ("1", "string_pattern_mismatch"),
        ("1.01", "string_pattern_mismatch"),
        ("2.0", "string_pattern_mismatch"),
        ("v1.0", "string_pattern_mismatch"),
    ],
    ids=["missing", "no-minor", "leading-zero", "another-major", "prefixed"],
)
def test_a_missing_or_malformed_contract_version_gets_422(
    client: TestClient,
    identity_provider: IdentityProvider,
    version: str | None,
    field_reason: str,
) -> None:
    response = claim_with(client, identity_provider, claim_body(), version)

    assert reason(response) == (422, "validation_error")
    assert fields_of(response) == [(VERSION_HEADER, field_reason)]
    assert contract_errors(response) == []


@pytest.mark.parametrize(
    ("body", "query", "fields"),
    [
        (
            {**claim_body(), "owner_id": "0193a6c1-0000-7000-8000-000000000001"},
            "",
            [("owner_id", "owner_override_forbidden")],
        ),
        (
            claim_body(owner_id="0193a6c1-0000-7000-8000-000000000001"),
            "",
            [("extractor.owner_id", "owner_override_forbidden")],
        ),
        (
            claim_body(),
            "?owner_id=0193a6c1-0000-7000-8000-000000000001",
            [("owner_id", "owner_override_forbidden")],
        ),
        ({**claim_body(), "priority": 1}, "", [("priority", "extra_forbidden")]),
    ],
    ids=["body", "extractor", "query", "unknown-field"],
)
def test_an_owner_id_or_an_unknown_field_gets_422(
    client: TestClient,
    identity_provider: IdentityProvider,
    body: dict[str, Any],
    query: str,
    fields: list[tuple[str, str]],
) -> None:
    response = claim_with(client, identity_provider, body, query=query)

    assert reason(response) == (422, "validation_error")
    assert fields_of(response) == fields
    assert contract_errors(response) == []


def test_without_a_token_the_answer_is_401_whatever_else_is_wrong(
    client: TestClient,
) -> None:
    response = client.post(
        f"{CLAIM}?owner_id=x", json={"owner_id": "x"}, headers={VERSION_HEADER: "1.7"}
    )

    assert reason(response) == (401, "not_authenticated")
    assert response.headers[VERSION_HEADER] == "1.1"
    assert contract_errors(response) == []


def test_a_persons_token_gets_403_as_the_contract_says(
    client: TestClient, alice: dict[str, str]
) -> None:
    response = client.post(
        CLAIM, json=claim_body(), headers={**alice, VERSION_HEADER: "1.0"}
    )

    assert reason(response) == (403, "access_denied")
    assert contract_errors(response) == []


def test_no_log_line_holds_the_lease_token_or_the_url(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every logger at DEBUG, except two: httpx2, the test's own client, logs each
    URL at INFO, and botocore.auth the signature it computes at DEBUG, which the
    API's ``log_as_json`` quiets (``test_logging_redaction.py``)."""
    uploaded(client, alice)
    caplog.set_level(logging.WARNING, logger="httpx2")
    caplog.set_level(logging.WARNING, logger="botocore.auth")
    # Last: it sets the capturing handler's level too.
    caplog.set_level(logging.DEBUG)

    response = extractor.claim()
    extractor.download()

    claimed = response.json()
    secrets = [
        claimed["lease"]["token"],
        claimed["document"]["download"]["url"],
        signature_of(claimed),
    ]
    assert any(record.levelno == logging.DEBUG for record in caplog.records)
    lines = "\n".join(JsonFormatter().format(record) for record in caplog.records)
    # Booleans only: a failing assert shows what it compares.
    assert [secret in caplog.text for secret in secrets] == [False] * 3
    assert [secret in lines for secret in secrets] == [False] * 3
    events = [
        (record.getMessage(), str(getattr(record, "job_id", None)))
        for record in caplog.records
        if record.getMessage().startswith("job.")
    ]
    assert events == [("job.claimed", claimed["job_id"])]


def test_each_claim_logs_how_long_it_took(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """On the monotonic clock: the API's clock stands still in the tests."""
    uploaded(client, alice)

    with caplog.at_level("INFO", logger="src.imports"):
        extractor.claim()
        extractor.claim()

    durations: list[tuple[str, bool]] = [
        (record.getMessage(), isinstance(getattr(record, "duration_ms", None), int))
        for record in caplog.records
        if record.getMessage() in {"job.claimed", "job.claim_empty"}
    ]
    assert durations == [("job.claimed", True), ("job.claim_empty", True)]


def claim_request(inference_location: str) -> ClaimRequest:
    return ClaimRequest.model_validate(
        claim_body(inference_location=inference_location)
    )


class SigningFailed(Exception):
    pass


async def test_the_url_is_signed_before_the_claims_transaction_commits(
    api_uow: UnitOfWork,
    object_store: ObjectStoreSettings,
    make_user: MakeUser,
    upload_directly: UploadDirectly,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the job locked, so no storage failure can end the lease before the URL
    exists: a URL that can't be signed leaves no attempt behind."""
    owner = await make_user("alice")
    job_id = await upload_directly(owner, STATEMENT)
    store = S3OriginalStore(object_store)

    def refuse(_key: str, _expires_in: timedelta) -> PresignedUrl:
        raise SigningFailed()

    monkeypatch.setattr(store, "presign_get", refuse)

    with pytest.raises(SigningFailed):
        await jobs.claim(
            JobQueue(api_uow, store, clock, TERMS, RETRIES),
            EXTRACTOR,
            claim_request("local"),
        )

    job, _lease, attempts = await queue_rows(api_uow, owner, job_id)
    assert (job.current_attempt_id, attempts) == (None, [])


async def test_a_withdrawal_while_consent_is_relied_on_waits_for_the_claim(
    api_uow: UnitOfWork,
    original_store: OriginalStore,
    make_user: MakeUser,
    upload_directly: UploadDirectly,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner's consent stays share-locked until the external extractor's URL is
    signed and committed, so a withdrawal is ordered after the grant, never
    acknowledged before it."""
    owner = await make_user("alice")
    await upload_directly(owner, STATEMENT)
    async with api_uow.owner_transaction(owner) as session:
        await session.execute(
            update(owner_settings).values(allow_cloud_processing=True)
        )
    start_attempt = repository.resume_or_start_attempt
    refusals: list[str | None] = []

    async def withdraw_meanwhile(
        session: AsyncSession,
        owner_id: OwnerId,
        job_id: UUID,
        file_id: UUID,
        lease_id: UUID,
        started_at: datetime,
        versions: ExtractorVersions,
    ) -> Attempt:
        with pytest.raises(DBAPIError) as refusal:
            async with api_uow.owner_transaction(owner) as other:
                await other.execute(text("SET LOCAL lock_timeout = '200ms'"))
                await other.execute(
                    update(owner_settings).values(allow_cloud_processing=False)
                )
        refusals.append(sqlstate(refusal.value))
        return await start_attempt(
            session,
            owner_id,
            job_id,
            file_id,
            lease_id,
            started_at,
            versions,
        )

    monkeypatch.setattr(repository, "resume_or_start_attempt", withdraw_meanwhile)

    claimed = await jobs.claim(
        JobQueue(api_uow, original_store, clock, TERMS, RETRIES),
        EXTRACTOR,
        claim_request("external"),
    )

    assert claimed is not None
    assert claimed.processing.external_inference_allowed
    # 55P03: lock_not_available.
    assert refusals == ["55P03"]


@pytest.mark.parametrize("inference_location", ["local", "external"])
async def test_a_lease_that_runs_out_before_its_job_is_locked_changes_nothing(
    api_uow: UnitOfWork,
    original_store: OriginalStore,
    make_user: MakeUser,
    upload_directly: UploadDirectly,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
    inference_location: str,
) -> None:
    """No attempt, and no failure for consent either: a stale lease writes
    nothing."""
    owner = await make_user("alice")
    job_id = await upload_directly(owner, STATEMENT)
    lock_leased_job = repository.lock_leased_job

    async def lock_after_the_lease(
        session: AsyncSession, job: UUID, lease: UUID
    ) -> LeasedJob | None:
        clock.advance(TERMS.lease)
        return await lock_leased_job(session, job, lease)

    monkeypatch.setattr(repository, "lock_leased_job", lock_after_the_lease)

    claimed = await jobs.claim(
        JobQueue(api_uow, original_store, clock, TERMS, RETRIES),
        EXTRACTOR,
        claim_request(inference_location),
    )

    assert claimed is None
    job, lease, attempts = await queue_rows(api_uow, owner, job_id)
    assert (job.stage, job.failure_reason, lease.ended_at, attempts) == (
        "reading",
        None,
        None,
        [],
    )


@pytest.fixture
def pausing_store(
    object_store: ObjectStoreSettings,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[OriginalStore, list[timedelta]]:
    """A store whose signing takes the time the test puts in the list, one entry
    per signature, on the API's clock: botocore dates it within that time."""
    store = S3OriginalStore(object_store)
    sign = store.presign_get
    pauses: list[timedelta] = []

    def sign_after_a_pause(key: str, expires_in: timedelta) -> PresignedUrl:
        signed = sign(key, expires_in)
        clock.advance(pauses.pop(0) if pauses else timedelta(0))
        return signed

    monkeypatch.setattr(store, "presign_get", sign_after_a_pause)
    return store, pauses


def test_a_pause_while_signing_makes_the_claim_sign_again_for_what_is_left(
    open_client: OpenClient,
    identity_provider: IdentityProvider,
    alice: dict[str, str],
    pausing_store: tuple[OriginalStore, list[timedelta]],
) -> None:
    """The signature may be dated as late as the end of the pause, so the first URL
    could outlive the lease: the second is three seconds shorter."""
    store, pauses = pausing_store
    pauses.append(timedelta(seconds=3))
    client = open_client(original_store=store)
    uploaded(client, alice)

    claimed = ControlledExtractor(client, identity_provider.service_token()).claim()

    assert signed_for(claimed.json())[1] == 116
    assert pauses == []


async def test_a_claim_whose_every_signature_comes_too_late_gets_204(
    open_client: OpenClient,
    identity_provider: IdentityProvider,
    alice: dict[str, str],
    pausing_store: tuple[OriginalStore, list[timedelta]],
    api_uow: UnitOfWork,
) -> None:
    """Its attempt rolls back with the transaction, and the lease runs out unused."""
    store, pauses = pausing_store
    pauses += [timedelta(seconds=3), timedelta(seconds=3)]
    client = open_client(original_store=store)
    import_id = uploaded(client, alice)

    response = ControlledExtractor(client, identity_provider.service_token()).claim()

    assert response.status_code == 204
    _job, lease, attempts = await queue_rows(
        api_uow, owner_of(client, alice), UUID(import_id)
    )
    assert (lease.ended_at, attempts) == (None, [])


def test_behind_a_root_path_every_internal_response_names_the_version(
    api_settings: ApiSettings, clock: FixedClock, identity_provider: IdentityProvider
) -> None:
    """A server that mounts the app under a root path leaves it in the path, and
    the router matches without it: so does the version stamp."""
    with TestClient(
        create_app(api_settings, clock),
        base_url=api_settings.public_url,
        root_path="/ledger",
    ) as client:
        responses = [
            client.post(
                "/ledger/internal/v1/jobs/claim",
                json=claim_body(),
                headers={
                    "Authorization": f"Bearer {identity_provider.service_token()}",
                    VERSION_HEADER: "1.0",
                },
            ),
            client.post("/ledger/internal/v1/jobs/claim", json=claim_body()),
        ]

    assert [response.status_code for response in responses] == [204, 401]
    assert [response.headers.get(VERSION_HEADER) for response in responses] == [
        "1.1",
        "1.1",
    ]


async def test_a_file_with_more_open_jobs_than_a_statement_takes_arguments_fails(
    api_uow: UnitOfWork, make_user: MakeUser, upload_directly: UploadDirectly
) -> None:
    """Uploads without a key can queue any number of jobs of one file while no
    extractor runs: failing them binds no argument per job."""
    owner = await make_user("alice")
    first = await upload_directly(owner, STATEMENT)
    async with api_uow.owner_transaction(owner) as session:
        file_id: UUID = (
            await session.execute(
                select(import_jobs.c.file_id).where(import_jobs.c.id == first)
            )
        ).scalar_one()
        # Never claimable, so no other test's claim takes one.
        await session.execute(
            text(
                "INSERT INTO portled.import_jobs"
                " (owner_id, job_type, file_id, stage, queued_at, next_claim_at)"
                " SELECT :owner, 'document_extraction', :file_id, 'queued', now(),"
                " '9999-12-31 00:00Z' FROM generate_series(1, :many)"
            ),
            {"owner": owner, "file_id": file_id, "many": ASYNCPG_MAX_ARGUMENTS},
        )

    async with api_uow.owner_transaction(owner) as session:
        await repository.fail_open_jobs(
            session, file_id, ImportFailureReason.ORIGINAL_UNAVAILABLE, "Gone."
        )
        still_open = await session.scalar(
            select(func.count())
            .select_from(import_jobs)
            .where(import_jobs.c.file_id == file_id, import_jobs.c.stage != "failed")
        )

    assert still_open == 0

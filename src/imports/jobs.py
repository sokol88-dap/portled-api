"""Claiming extraction jobs, and every request of a lease's holder
(docs/import-pipeline.md#jobs-leases-and-retries).

The only module that calls the job definer functions
(docs/data-model.md#security-definer-functions). A claim leases the next job, and
a request finds the lease of its token, in a transaction with no owner. Both then
work in the owner the job row names: the extractor never names one.
"""

import hashlib
import logging
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import Enum, auto
from http import HTTPStatus
from typing import NoReturn
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.identity import ServiceCaller
from src.catalog import repository as catalog
from src.common.clock import Clock
from src.common.errors import (
    AttemptMismatch,
    ChunkConflict,
    ChunkOutOfOrder,
    ChunksMissing,
    CloudProcessingDisabled,
    InvalidFields,
    LeaseLost,
    ObjectStoreUnavailable,
)
from src.common.fingerprints import fingerprint
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from src.imports import repository, results, service
from src.imports.core.checkpoints import ExtractorVersions
from src.imports.core.results import (
    CarryContext,
    ChunkResult,
    CompleteRequest,
    chunk_problems,
    refs_named,
)
from src.imports.core.retries import (
    LEASE_EXPIRED,
    FailureClass,
    FailureReason,
    ImportFailureReason,
    RetryPolicy,
    classify,
    exhausted_detail,
    permanent_detail,
)
from src.imports.core.stages import ImportStage, advanced
from src.imports.internal_schemas import (
    AttemptInfo,
    AttemptRef,
    Catalog,
    CatalogAccount,
    CatalogAsset,
    CatalogIdentifier,
    CatalogInstitution,
    Checkpoint,
    ChunkAccepted,
    ClaimRequest,
    ClaimResponse,
    CompletedChunk,
    CompleteResponse,
    DocumentToRead,
    DownloadUrl,
    ExtractorInfo,
    FailRequest,
    FailResponse,
    HeartbeatRequest,
    HeartbeatResponse,
    Hints,
    JobContext,
    LeaseGrant,
    Limits,
    Processing,
    ReleaseResponse,
)
from src.imports.object_store import OriginalStore, PresignedUrl
from src.imports.repository import HeldJob, Lease, LeaseEnd, StorageState, StoredFile
from src.imports.results import DraftOf, EarlierDraft, SavedChunk
from src.ledger.idempotency import Reply

logger = logging.getLogger(__name__)

# 256 bits, as the contract promises.
LEASE_TOKEN_BYTES = 32
# SigV4 dates a signature to the whole second, so without this a URL signed late in
# a second could outlive its lease by a fraction of one.
SIGNING_MARGIN = timedelta(seconds=1)
SIGNING_TRIES = 2
# Jobs a claim fails for consent, or finds failed meanwhile, before it answers that
# none is available.
MAX_JOBS_TRIED = 10
CONSENT_DETAIL = (
    "Cloud processing is off for this owner. Turn on allow_cloud_processing in the"
    " settings, then upload the file again."
)
_LEASE_NEXT = text(
    "SELECT job_id, owner_id, lease_id, expired_lease_id"
    " FROM portled.claim_extraction_job("
    "CAST(:job_types AS text[]), :holder, :claimed_at, :expires_at, :token_sha256,"
    " :max_technical_failures)"
)
_LEASE_FOR_TOKEN = text(
    "SELECT job_id, owner_id, lease_id FROM portled.job_lease_for_token(:token_sha256)"
)


@dataclass(frozen=True, slots=True)
class LeaseTerms:
    """How long a lease lasts, and the longest life of a presigned URL."""

    lease: timedelta
    presign_limit: timedelta


@dataclass(frozen=True, slots=True)
class JobQueue:
    """What every request about a job works with."""

    uow: UnitOfWork
    store: OriginalStore
    clock: Clock
    terms: LeaseTerms
    retries: RetryPolicy


@dataclass(frozen=True, slots=True)
class _Leased:
    job_id: UUID
    owner_id: OwnerId
    lease_id: UUID


@dataclass(frozen=True, slots=True)
class _Held:
    """A live lease, with its job locked, as of ``now`` on the API's clock."""

    job: HeldJob
    lease: Lease
    now: datetime


@dataclass(frozen=True, slots=True)
class _Renewed:
    expires_at: datetime
    allowed: bool


class _Passed(Enum):
    """Why a claim goes on to the next job."""

    GONE = auto()
    REFUSED_FOR_CONSENT = auto()


class _LeaseRanOut(Exception):
    """Too late to hand out a URL. Its transaction rolls back."""


async def claim(
    queue: JobQueue, caller: ServiceCaller, request: ClaimRequest
) -> ClaimResponse | None:
    """The next job, leased to the caller, or ``None`` if there is none for it.

    An external model never gets a job whose owner hasn't allowed cloud processing:
    the job fails, no URL is made, and the claim takes the next one.
    """
    started = time.perf_counter_ns()
    holder = request.extractor.instance_id
    for _ in range(MAX_JOBS_TRIED):
        token = secrets.token_urlsafe(LEASE_TOKEN_BYTES)
        claimed_at = queue.clock.now()
        expires_at = claimed_at + queue.terms.lease
        leased = await _lease_next(queue, request, claimed_at, expires_at, token)
        if leased is None:
            break
        try:
            handed = await _hand_out(queue, request, leased, token, expires_at)
        except _LeaseRanOut:
            logger.info(
                "job.lease_expired",
                extra={"job_id": leased.job_id, "lease_id": leased.lease_id},
            )
            return None
        if handed is _Passed.REFUSED_FOR_CONSENT:
            logger.info(
                "job.consent_refused",
                extra={"job_id": leased.job_id, "lease_id": leased.lease_id},
            )
        if isinstance(handed, _Passed):
            continue
        logger.info(
            "job.claimed",
            extra={
                "job_id": leased.job_id,
                "attempt_id": handed.attempt.attempt_id,
                "lease_id": leased.lease_id,
                "holder": holder,
                "client_id": caller.client_id,
                "duration_ms": _since(started),
            },
        )
        return handed
    logger.info(
        "job.claim_empty",
        extra={
            "holder": holder,
            "client_id": caller.client_id,
            "duration_ms": _since(started),
        },
    )
    return None


async def heartbeat(
    queue: JobQueue, token: str, job_id: UUID, request: HeartbeatRequest
) -> HeartbeatResponse:
    """Renew the lease and move the job to the reported phase, never back."""
    leased = await _lease_of(queue.uow, token, job_id)
    response = None
    async with queue.uow.owner_transaction(leased.owner_id) as session:
        held = await _held(session, queue.clock, leased, request.attempt_id)
        renewed = await _renew(session, held)
        if renewed is not None:
            await repository.advance_stage(
                session, job_id, advanced(held.job.stage, ImportStage(request.phase))
            )
            response = HeartbeatResponse(
                lease_expires_at=renewed.expires_at,
                external_inference_allowed=renewed.allowed,
            )
    if response is None:
        _refused_for_consent(leased)
    return response


async def renew_download_url(
    queue: JobQueue, token: str, job_id: UUID, request: AttemptRef
) -> DownloadUrl:
    """Renew the lease, and sign a URL of the job's original that expires with it
    at the latest."""
    leased = await _lease_of(queue.uow, token, job_id)
    download = None
    async with queue.uow.owner_transaction(leased.owner_id) as session:
        held = await _held(session, queue.clock, leased, request.attempt_id)
        renewed = await _renew(session, held)
        if renewed is not None:
            download = _download_url(queue, held.job.file.storage_key, renewed)
    if download is None:
        _refused_for_consent(leased)
    return download


async def job_context(queue: JobQueue, token: str, job_id: UUID) -> JobContext:
    """The job's owner's catalog, read under that owner's row policies.

    Its three reads see one committed state, so no account names an institution
    the snapshot lacks. The lease is checked once they are done: the answer leaves
    only while the lease is still live.
    """
    leased = await _lease_of(queue.uow, token, job_id)
    async with queue.uow.owner_transaction(
        leased.owner_id, isolation="REPEATABLE READ"
    ) as session:
        institutions = await catalog.list_institutions(session, None, None)
        accounts = await catalog.list_accounts(session, None, None)
        assets = await catalog.list_assets(session, None, None, None)
    async with queue.uow.owner_transaction(leased.owner_id) as session:
        held = await _held(session, queue.clock, leased)
    return JobContext(
        catalog=Catalog(
            institutions=[
                CatalogInstitution(
                    institution_id=institution.id,
                    name=institution.name,
                    type=institution.type,
                    country=institution.country,
                )
                for institution in institutions
            ],
            accounts=[
                CatalogAccount(
                    account_id=account.id,
                    label=account.label,
                    kind=account.kind,
                    institution_id=account.institution_id,
                    currencies=list(account.currencies),
                    closed_on=account.closed_on,
                )
                for account in accounts
            ],
            assets=[
                CatalogAsset(
                    asset_id=asset.id,
                    asset_class=asset.asset_class,
                    name=asset.name,
                    identifiers=[
                        CatalogIdentifier(
                            scheme=identifier.scheme,
                            value=identifier.value,
                            exchange=identifier.exchange,
                            network=identifier.network,
                        )
                        for identifier in asset.identifiers
                    ],
                )
                for asset in assets
            ],
        ),
        hints=Hints(account_id=held.job.account_hint_id, language=held.job.language),
    )


async def report_failure(
    queue: JobQueue,
    token: str,
    job_id: UUID,
    request: FailRequest,
    sent: Mapping[str, object],
) -> Reply:
    """End the lease, and fail the job or queue it again, as the reason's class says.

    A report on the original is checked against the store first, outside any
    transaction. The same body again, as ``sent``, gets the stored answer.
    """
    leased = await _lease_of(queue.uow, token, job_id)
    digest = fingerprint(sent)
    kind = classify(request.reason)
    blamed: tuple[StoredFile, StorageState] | None = None
    if kind is FailureClass.ORIGINAL:
        checked = await _check_original(queue, leased, digest, request)
        if isinstance(checked, Reply):
            return checked
        blamed = checked
    async with queue.uow.owner_transaction(leased.owner_id) as session:
        if blamed is not None:
            # The file before its jobs, in the order marking it locks them.
            await repository.lock_file(session, blamed[0].id)
        held = await _held_or_replayed(
            session, queue.clock, leased, request.attempt_id, digest
        )
        if isinstance(held, Reply):
            return held
        outcome = await _apply_failure(
            session, queue.retries, held, request, kind, blamed
        )
        body = outcome.model_dump(mode="json")
        await repository.end_lease(session, leased.lease_id, held.now, LeaseEnd.FAILED)
        await repository.store_end(session, leased.lease_id, digest, body)
    logger.info(
        "job.failed",
        extra={
            "job_id": job_id,
            "lease_id": leased.lease_id,
            "reason": request.reason.value,
            "detail_code": request.detail_code,
            "outcome": outcome.outcome,
        },
    )
    return Reply(HTTPStatus.OK, body)


async def release(
    queue: JobQueue,
    token: str,
    job_id: UUID,
    request: AttemptRef,
    sent: Mapping[str, object],
) -> Reply:
    """End the lease and give the job back, claimable at once, in its place in the
    queue, with no failure counted. The same body again, as ``sent``, gets the
    stored answer."""
    leased = await _lease_of(queue.uow, token, job_id)
    digest = fingerprint(sent)
    async with queue.uow.owner_transaction(leased.owner_id) as session:
        held = await _held_or_replayed(
            session, queue.clock, leased, request.attempt_id, digest
        )
        if isinstance(held, Reply):
            return held
        body = ReleaseResponse(job_id=job_id).model_dump(mode="json")
        await repository.end_lease(
            session, leased.lease_id, held.now, LeaseEnd.RELEASED
        )
        await repository.requeue_job(session, job_id)
        await repository.store_end(session, leased.lease_id, digest, body)
    logger.info("job.released", extra={"job_id": job_id, "lease_id": leased.lease_id})
    return Reply(HTTPStatus.OK, body)


async def save_chunk(
    queue: JobQueue,
    token: str,
    job_id: UUID,
    chunk_no: int,
    chunk: ChunkResult,
    sent: Mapping[str, object],
) -> Reply:
    """Save the attempt's next chunk, as ``sent``, and extend the lease. The same
    chunk again writes nothing, and other content for it is refused.

    Consent is checked as at a heartbeat, a repeated chunk's too: a withdrawal fails
    the job instead.
    """
    leased = await _lease_of(queue.uow, token, job_id)
    digest = fingerprint(sent)
    reply = None
    async with queue.uow.owner_transaction(leased.owner_id) as session:
        held = await _held(session, queue.clock, leased, chunk.attempt_id)
        saved = await results.saved_count(session, chunk.attempt_id)
        if chunk_no > saved + 1:
            raise ChunkOutOfOrder(saved + 1)
        if chunk_no <= saved:
            reply = await _saved_again(session, held, chunk, chunk_no, digest)
        else:
            reply = await _save_next(session, held, chunk, chunk_no, sent, digest)
    if reply is None:
        _refused_for_consent(leased)
    if not reply.replayed:
        logger.info(
            "job.chunk_saved",
            extra={
                "job_id": job_id,
                "attempt_id": chunk.attempt_id,
                "lease_id": leased.lease_id,
                "chunk_no": chunk_no,
                "fragments": len(chunk.fragments),
                "items": len(chunk.items),
            },
        )
    return reply


async def complete(
    queue: JobQueue,
    token: str,
    job_id: UUID,
    request: CompleteRequest,
    sent: Mapping[str, object],
) -> Reply:
    """Merge the attempt's saved chunks into draft items and evidence, check and
    match them, record what the extractor found, move the job to review and end the
    lease, all at once. The same body again, as ``sent``, gets the stored answer.

    A job extracted before keeps what still holds of its owner's review, and gets a
    new revision, because its draft is another one.

    Its original is locked before its job, in the order marking the original
    unavailable locks them.
    """
    leased = await _lease_of(queue.uow, token, job_id)
    digest = fingerprint(sent)
    async with queue.uow.owner_transaction(leased.owner_id) as session:
        file_id = await repository.file_of_job(session, job_id)
        await repository.lock_file(session, file_id)
        held = await _held_or_replayed(
            session, queue.clock, leased, request.attempt_id, digest
        )
        if isinstance(held, Reply):
            return held
        saved = await results.saved_count(session, request.attempt_id)
        if request.chunk_count != saved:
            raise ChunksMissing(saved + 1)
        draft_of = DraftOf(leased.owner_id, file_id, job_id, request.attempt_id)
        revision = held.job.revision
        earlier_id = await repository.draft_before(session, request.attempt_id)
        if earlier_id is not None:
            draft_of = replace(draft_of, replaces=EarlierDraft(earlier_id, revision))
            revision += 1
        draft = await results.save_draft(session, draft_of, saved)
        await repository.record_detected_format(
            session, file_id, request.document.detected_format
        )
        await repository.complete_attempt(
            session,
            request.attempt_id,
            held.now,
            {
                "coverage": request.coverage.model_dump(mode="json"),
                "usage": request.usage.model_dump(mode="json"),
                "sections": [
                    section.model_dump(mode="json") for section in draft.sections
                ],
            },
        )
        await repository.move_to_review(session, job_id, revision)
        body = CompleteResponse(
            job_id=job_id,
            attempt_id=request.attempt_id,
            stage="review",
            item_count=draft.item_count,
        ).model_dump(mode="json")
        await repository.end_lease(
            session, leased.lease_id, held.now, LeaseEnd.COMPLETED
        )
        await repository.store_end(session, leased.lease_id, digest, body)
    logger.info(
        "job.completed",
        extra={
            "job_id": job_id,
            "attempt_id": request.attempt_id,
            "lease_id": leased.lease_id,
            "item_count": draft.item_count,
        },
    )
    return Reply(HTTPStatus.OK, body)


async def _saved_again(
    session: AsyncSession,
    held: _Held,
    chunk: ChunkResult,
    chunk_no: int,
    digest: bytes,
) -> Reply | None:
    """A saved chunk sent again: the same one is answered as it was, and writes
    nothing, not even the lease's expiry. ``None`` if consent was withdrawn."""
    if await results.chunk_digest(session, chunk.attempt_id, chunk_no) != digest:
        raise ChunkConflict()
    if await _consent(session, held) is None:
        return None
    accepted = ChunkAccepted(
        chunk_no=chunk_no,
        digest=digest.hex(),
        next_chunk_no=chunk_no + 1,
        lease_expires_at=held.lease.expires_at,
    )
    return Reply(HTTPStatus.OK, accepted.model_dump(mode="json"), replayed=True)


async def _save_next(
    session: AsyncSession,
    held: _Held,
    chunk: ChunkResult,
    chunk_no: int,
    sent: Mapping[str, object],
    digest: bytes,
) -> Reply | None:
    """The attempt's next chunk, checked against the earlier fragments it names.
    ``None`` if consent was withdrawn."""
    named = refs_named(chunk)
    earlier_refs = await results.known_refs(session, chunk.attempt_id, named)
    problems = chunk_problems(chunk, chunk_no, earlier_refs)
    if problems:
        raise InvalidFields(*problems)
    renewed = await _renew(session, held)
    if renewed is None:
        return None
    await results.insert_chunk(
        session, held.job.owner_id, held.lease.id, chunk, sent, digest, held.now
    )
    await repository.record_progress(
        session,
        held.job.id,
        held.lease.id,
        advanced(held.job.stage, ImportStage.EXTRACTING),
    )
    accepted = ChunkAccepted(
        chunk_no=chunk_no,
        digest=digest.hex(),
        next_chunk_no=chunk_no + 1,
        lease_expires_at=renewed.expires_at,
    )
    return Reply(HTTPStatus.CREATED, accepted.model_dump(mode="json"))


async def _lease_of(uow: UnitOfWork, token: str, job_id: UUID) -> _Leased:
    """The lease of the token. A token that names no lease of this job, unknown or
    another job's, isn't this job's current lease: nothing more is read."""
    async with uow.system_transaction() as session:
        found = (
            await session.execute(_LEASE_FOR_TOKEN, {"token_sha256": _hashed(token)})
        ).one_or_none()
    if found is None or found.job_id != job_id:
        raise LeaseLost(LeaseEnd.SUPERSEDED)
    return _Leased(found.job_id, OwnerId(found.owner_id), found.lease_id)


async def _held(
    session: AsyncSession,
    clock: Clock,
    leased: _Leased,
    attempt_id: UUID | None = None,
) -> _Held:
    """Lock the job, then read its lease and the time, so neither a takeover nor a
    renewal can come in between."""
    job, lease = await _locked(session, leased)
    return _checked(job, lease, clock.now(), attempt_id)


async def _held_or_replayed(
    session: AsyncSession,
    clock: Clock,
    leased: _Leased,
    attempt_id: UUID,
    digest: bytes,
) -> _Held | Reply:
    """As ``_held``, for a request that ends the lease: the request that ended it,
    coming again, gets the stored answer, even once the lease has ended."""
    job, lease = await _locked(session, leased)
    if lease.end_digest == digest and lease.end_response is not None:
        return Reply(HTTPStatus.OK, lease.end_response, replayed=True)
    return _checked(job, lease, clock.now(), attempt_id)


async def _locked(session: AsyncSession, leased: _Leased) -> tuple[HeldJob, Lease]:
    job = await repository.lock_job(session, leased.job_id)
    return job, await repository.find_lease(session, leased.lease_id)


def _checked(
    job: HeldJob, lease: Lease, now: datetime, attempt_id: UUID | None
) -> _Held:
    """An expired lease is logged once, by the claim that ends it."""
    refusal = _refusal(job, lease, now)
    if refusal is not None:
        raise LeaseLost(refusal)
    if attempt_id is not None and attempt_id != lease.attempt_id:
        raise AttemptMismatch()
    return _Held(job, lease, now)


def _refusal(job: HeldJob, lease: Lease, now: datetime) -> LeaseEnd | None:
    """Why the lease can't act on its job, or ``None``. A holder whose job has another
    lease now was superseded, however its own lease ended."""
    if job.current_lease_id is not None and job.current_lease_id != lease.id:
        return LeaseEnd.SUPERSEDED
    if lease.end_reason is not None:
        return LeaseEnd(lease.end_reason)
    if job.current_lease_id is None or lease.expires_at <= now:
        return LeaseEnd.EXPIRED
    return None


async def _renew(session: AsyncSession, held: _Held) -> _Renewed | None:
    """Extend the lease from now by the duration its claim granted, whatever the
    API's setting is now, unless the owner has withdrawn consent (``_consent``)."""
    allowed = await _consent(session, held)
    if allowed is None:
        return None
    expires_at = held.now + held.lease.duration
    await repository.extend_lease(session, held.lease.id, expires_at)
    return _Renewed(expires_at, allowed)


async def _consent(session: AsyncSession, held: _Held) -> bool | None:
    """Whether the owner allows cloud processing, or ``None`` when they have
    withdrawn it from an external extractor: then the job fails. The consent stays
    share-locked until the transaction ends, as at the claim."""
    allowed = await catalog.lock_cloud_consent(session, held.job.owner_id)
    if held.lease.inference_location == "external" and not allowed:
        await repository.fail_leased_job(
            session,
            held.job.id,
            held.lease.id,
            held.now,
            ImportFailureReason.CLOUD_PROCESSING_DISABLED,
            CONSENT_DETAIL,
        )
        return None
    return allowed


def _download_url(queue: JobQueue, key: str, renewed: _Renewed) -> DownloadUrl:
    try:
        signed = _sign_within_lease(queue, key, renewed.expires_at)
    except _LeaseRanOut:
        raise LeaseLost(LeaseEnd.EXPIRED) from None
    return DownloadUrl(url=signed.url, expires_at=signed.expires_at)


def _refused_for_consent(leased: _Leased) -> NoReturn:
    logger.info(
        "job.consent_refused",
        extra={"job_id": leased.job_id, "lease_id": leased.lease_id},
    )
    raise CloudProcessingDisabled()


async def _check_original(
    queue: JobQueue, leased: _Leased, digest: bytes, request: FailRequest
) -> tuple[StoredFile, StorageState] | Reply | None:
    """What the store holds of the job's original, or ``None`` if it holds the right
    bytes or can't be reached: then the report counts as a technical failure. A
    checksum mismatch is checked with a hash of the API's own download."""
    async with queue.uow.owner_transaction(leased.owner_id) as session:
        held = await _held_or_replayed(
            session, queue.clock, leased, request.attempt_id, digest
        )
    if isinstance(held, Reply):
        return held
    seen = held.job.file
    read_bytes = request.reason is FailureReason.ORIGINAL_CHECKSUM_MISMATCH
    try:
        state = await service.object_state(queue.store, seen, read_bytes=read_bytes)
    except ObjectStoreUnavailable:
        return None
    return None if state is StorageState.STORED else (seen, state)


async def _apply_failure(
    session: AsyncSession,
    retries: RetryPolicy,
    held: _Held,
    request: FailRequest,
    kind: FailureClass,
    blamed: tuple[StoredFile, StorageState] | None,
) -> FailResponse:
    """``blamed`` is what the store holds of an original found missing or
    different. Marking it fails every open job of the file, this one too."""
    if kind is FailureClass.PERMANENT:
        return await _fail(
            session,
            held,
            ImportFailureReason(request.reason),
            permanent_detail(request.reason),
        )
    if blamed is not None and await service.mark_unavailable(session, *blamed):
        return _failed(held, ImportFailureReason.ORIGINAL_UNAVAILABLE)
    return await _count_technical_failure(session, retries, held, request)


async def _count_technical_failure(
    session: AsyncSession, retries: RetryPolicy, held: _Held, request: FailRequest
) -> FailResponse:
    failures = held.job.technical_failures + 1
    await repository.record_technical_failure(
        session, held.job.id, failures, request.reason
    )
    if retries.exhausted(failures):
        return await _fail(
            session,
            held,
            ImportFailureReason.EXTRACTION_RETRIES_EXHAUSTED,
            exhausted_detail(request.reason),
        )
    next_claim_at = held.now + retries.backoff(failures)
    await repository.requeue_job(session, held.job.id, next_claim_at)
    return FailResponse(
        job_id=held.job.id,
        outcome="requeued",
        stage="queued",
        failure_reason=None,
        next_claim_at=next_claim_at,
    )


async def _fail(
    session: AsyncSession, held: _Held, reason: ImportFailureReason, detail: str
) -> FailResponse:
    await repository.fail_leased_job(
        session, held.job.id, held.lease.id, held.now, reason, detail
    )
    return _failed(held, reason)


def _failed(held: _Held, reason: ImportFailureReason) -> FailResponse:
    return FailResponse(
        job_id=held.job.id,
        outcome="failed",
        stage="failed",
        failure_reason=reason,
        next_claim_at=None,
    )


async def _hand_out(
    queue: JobQueue,
    request: ClaimRequest,
    leased: _Leased,
    token: str,
    expires_at: datetime,
) -> ClaimResponse | _Passed:
    """In the job's owner, with the job locked and the owner's consent share-locked
    until the URL is signed, so neither a storage failure nor a withdrawal can
    commit in between. The response leaves only once all of it has committed."""
    clock = queue.clock
    inference_location = request.extractor.inference_location
    async with queue.uow.owner_transaction(leased.owner_id) as session:
        job = await repository.lock_leased_job(session, leased.job_id, leased.lease_id)
        if job is None:
            return _Passed.GONE
        if clock.now() >= expires_at:
            raise _LeaseRanOut()
        allowed = await catalog.lock_cloud_consent(session, leased.owner_id)
        if inference_location == "external" and not allowed:
            await repository.fail_leased_job(
                session,
                leased.job_id,
                leased.lease_id,
                clock.now(),
                ImportFailureReason.CLOUD_PROCESSING_DISABLED,
                CONSENT_DETAIL,
            )
            return _Passed.REFUSED_FOR_CONSENT
        attempt = await repository.resume_or_start_attempt(
            session,
            leased.owner_id,
            leased.job_id,
            job.file_id,
            leased.lease_id,
            clock.now(),
            _versions(request.extractor),
        )
        saved = await results.saved_chunks(session, attempt.id)
        download = _sign_within_lease(queue, job.storage_key, expires_at)
        lease_seconds = int(queue.terms.lease.total_seconds())
        return ClaimResponse(
            job_id=leased.job_id,
            job_type=job.job_type,
            attempt=AttemptInfo(
                attempt_id=attempt.id,
                attempt_no=attempt.attempt_no,
                # As the contract says: it has saved chunks of an earlier lease.
                resumed=bool(saved),
            ),
            lease=LeaseGrant(
                token=token,
                expires_at=expires_at,
                duration_seconds=lease_seconds,
                heartbeat_interval_seconds=lease_seconds // 3,
            ),
            document=DocumentToRead(
                sha256=job.sha256.hex(),
                size_bytes=job.size_bytes,
                language_hint=job.language,
                download=DownloadUrl(url=download.url, expires_at=download.expires_at),
            ),
            processing=Processing(external_inference_allowed=allowed),
            checkpoint=_checkpoint(saved),
            limits=Limits(),
        )


def _versions(extractor: ExtractorInfo) -> ExtractorVersions:
    return ExtractorVersions(
        extractor_version=extractor.extractor_version,
        reader_version=extractor.reader_version,
        chunking_version=extractor.chunking_version,
        schema_version=extractor.schema_version,
        instruction_version=extractor.instruction_version,
        model_identifier=extractor.model_identifier,
        inference_location=extractor.inference_location,
    )


def _checkpoint(saved: list[SavedChunk]) -> Checkpoint:
    """Where a resumed extractor goes on: after the last saved chunk, with what
    that chunk handed on."""
    return Checkpoint(
        next_chunk_no=len(saved) + 1,
        completed_chunks=[
            CompletedChunk(
                chunk_no=chunk.chunk_no,
                digest=chunk.digest.hex(),
                locator=chunk.locator,
            )
            for chunk in saved
        ],
        carry_in=CarryContext.model_validate(saved[-1].carry_out) if saved else None,
    )


def _sign_within_lease(queue: JobQueue, key: str, expires_at: datetime) -> PresignedUrl:
    """For what is left of the lease, checked again once signed: the signature takes
    its date from a reading of the time no earlier than ours, and a pause can make
    it much later. Another try sizes the URL from then."""
    clock = queue.clock
    for _ in range(SIGNING_TRIES):
        life = timedelta(
            seconds=int(
                min(
                    queue.terms.presign_limit,
                    expires_at - clock.now() - SIGNING_MARGIN,
                ).total_seconds()
            )
        )
        if life < timedelta(seconds=1):
            break
        signed = queue.store.presign_get(key, life)
        if clock.now() + life <= expires_at:
            return signed
    raise _LeaseRanOut()


async def _lease_next(
    queue: JobQueue,
    request: ClaimRequest,
    claimed_at: datetime,
    expires_at: datetime,
    token: str,
) -> _Leased | None:
    """Only the token's SHA-256 is stored: the token is returned once. Each expired
    lease the claim ended, and each job it failed at the limit, is logged once it
    has committed."""
    async with queue.uow.system_transaction() as session:
        found = (
            await session.execute(
                _LEASE_NEXT,
                {
                    "job_types": request.job_types,
                    "holder": request.extractor.instance_id,
                    "claimed_at": claimed_at,
                    "expires_at": expires_at,
                    "token_sha256": _hashed(token),
                    "max_technical_failures": queue.retries.max_technical_failures,
                },
            )
        ).all()
    leased = None
    for row in found:
        expired = {"job_id": row.job_id, "lease_id": row.expired_lease_id}
        if row.expired_lease_id is not None:
            logger.info("job.lease_expired", extra=expired)
        if row.lease_id is None:
            logger.info(
                "job.failed",
                extra={**expired, "reason": LEASE_EXPIRED, "outcome": "failed"},
            )
        else:
            leased = _Leased(row.job_id, OwnerId(row.owner_id), row.lease_id)
    return leased


def _hashed(token: str) -> bytes:
    return hashlib.sha256(token.encode("ascii")).digest()


def _since(started: int) -> int:
    """Milliseconds on the monotonic clock: the API's clock can stand still."""
    return (time.perf_counter_ns() - started) // 1_000_000

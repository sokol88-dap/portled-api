"""Claiming extraction jobs (docs/import-pipeline.md#jobs-leases-and-retries).

The only module that calls the job definer functions
(docs/data-model.md#security-definer-functions). A claim leases the next job in a
transaction with no owner, then works in the owner the job row names: the extractor
never names one.
"""

import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum, auto
from uuid import UUID

from sqlalchemy import text

from src.auth.identity import ServiceCaller
from src.catalog import repository as catalog
from src.common.clock import Clock
from src.common.errors import CLOUD_PROCESSING_DISABLED
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from src.imports import repository
from src.imports.internal_schemas import (
    AttemptInfo,
    Checkpoint,
    ClaimRequest,
    ClaimResponse,
    DocumentToRead,
    DownloadUrl,
    LeaseGrant,
    Limits,
    Processing,
)
from src.imports.object_store import OriginalStore, PresignedUrl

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
    "SELECT job_id, owner_id, lease_id FROM portled.claim_extraction_job("
    "CAST(:job_types AS text[]), :holder, :claimed_at, :expires_at, :token_sha256)"
)


@dataclass(frozen=True, slots=True)
class LeaseTerms:
    """How long a lease lasts, and the longest life of a presigned URL."""

    lease: timedelta
    presign_limit: timedelta


@dataclass(frozen=True, slots=True)
class _Leased:
    job_id: UUID
    owner_id: OwnerId
    lease_id: UUID


class _Passed(Enum):
    """Why a claim goes on to the next job."""

    GONE = auto()
    REFUSED_FOR_CONSENT = auto()


class _LeaseRanOut(Exception):
    """Too late to hand the job out. Its transaction rolls back, and the lease runs
    out unused, as after a lost response."""


async def claim(
    uow: UnitOfWork,
    store: OriginalStore,
    clock: Clock,
    terms: LeaseTerms,
    caller: ServiceCaller,
    request: ClaimRequest,
) -> ClaimResponse | None:
    """The next job, leased to the caller, or ``None`` if there is none for it.

    An external model never gets a job whose owner hasn't allowed cloud processing:
    the job fails, no URL is made, and the claim takes the next one.
    """
    holder = request.extractor.instance_id
    for _ in range(MAX_JOBS_TRIED):
        token = secrets.token_urlsafe(LEASE_TOKEN_BYTES)
        claimed_at = clock.now()
        expires_at = claimed_at + terms.lease
        leased = await _lease_next(uow, request, claimed_at, expires_at, token)
        if leased is None:
            break
        try:
            handed = await _hand_out(
                uow, store, clock, terms, request, leased, token, expires_at
            )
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
            },
        )
        return handed
    logger.info(
        "job.claim_empty", extra={"holder": holder, "client_id": caller.client_id}
    )
    return None


async def _hand_out(
    uow: UnitOfWork,
    store: OriginalStore,
    clock: Clock,
    terms: LeaseTerms,
    request: ClaimRequest,
    leased: _Leased,
    token: str,
    expires_at: datetime,
) -> ClaimResponse | _Passed:
    """In the job's owner, with the job locked and the owner's consent share-locked
    until the URL is signed, so neither a storage failure nor a withdrawal can
    commit in between. The response leaves only once all of it has committed."""
    async with uow.owner_transaction(leased.owner_id) as session:
        job = await repository.lock_leased_job(session, leased.job_id, leased.lease_id)
        if job is None:
            return _Passed.GONE
        if clock.now() >= expires_at:
            raise _LeaseRanOut()
        allowed = await catalog.lock_cloud_consent(session, leased.owner_id)
        if request.extractor.inference_location == "external" and not allowed:
            await repository.fail_leased_job(
                session,
                leased.job_id,
                leased.lease_id,
                clock.now(),
                CLOUD_PROCESSING_DISABLED,
                CONSENT_DETAIL,
            )
            return _Passed.REFUSED_FOR_CONSENT
        attempt = await repository.start_attempt(
            session,
            leased.owner_id,
            leased.job_id,
            job.file_id,
            leased.lease_id,
            clock.now(),
        )
        download = _sign_within_lease(
            store, job.storage_key, clock, expires_at, terms.presign_limit
        )
        lease_seconds = int(terms.lease.total_seconds())
        return ClaimResponse(
            job_id=leased.job_id,
            job_type=job.job_type,
            attempt=AttemptInfo(
                attempt_id=attempt.id, attempt_no=attempt.attempt_no, resumed=False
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
            checkpoint=Checkpoint(),
            limits=Limits(),
        )


def _sign_within_lease(
    store: OriginalStore,
    key: str,
    clock: Clock,
    expires_at: datetime,
    presign_limit: timedelta,
) -> PresignedUrl:
    """For what is left of the lease, checked again once signed: the signature takes
    its date from a reading of the time no earlier than ours, and a pause can make
    it much later. Another try sizes the URL from then."""
    for _ in range(SIGNING_TRIES):
        life = timedelta(
            seconds=int(
                min(
                    presign_limit, expires_at - clock.now() - SIGNING_MARGIN
                ).total_seconds()
            )
        )
        if life < timedelta(seconds=1):
            break
        signed = store.presign_get(key, life)
        if clock.now() + life <= expires_at:
            return signed
    raise _LeaseRanOut()


async def _lease_next(
    uow: UnitOfWork,
    request: ClaimRequest,
    claimed_at: datetime,
    expires_at: datetime,
    token: str,
) -> _Leased | None:
    """Only the token's SHA-256 is stored: the token is returned once."""
    async with uow.system_transaction() as session:
        found = (
            await session.execute(
                _LEASE_NEXT,
                {
                    "job_types": request.job_types,
                    "holder": request.extractor.instance_id,
                    "claimed_at": claimed_at,
                    "expires_at": expires_at,
                    "token_sha256": hashlib.sha256(token.encode("ascii")).digest(),
                },
            )
        ).one_or_none()
    if found is None:
        return None
    return _Leased(found.job_id, OwnerId(found.owner_id), found.lease_id)

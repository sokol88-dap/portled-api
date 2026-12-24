"""Queries on stored files and import jobs, in the caller's owner transaction."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Row,
    Select,
    and_,
    delete,
    func,
    not_,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncSession

from src.common import errors
from src.common.ids import OwnerId, new_id
from src.imports.core.checkpoints import ExtractorVersions, checkpoint_key
from src.imports.core.retries import ImportFailureReason
from src.imports.core.stages import LEASED_STAGES, OPEN_STAGES, ImportStage
from src.imports.tables import (
    import_attempts,
    import_chunks,
    import_jobs,
    job_leases,
    stored_files,
)


class StorageState(StrEnum):
    PENDING = "pending"
    STORED = "stored"
    # The same word as a field reason, which only common/errors.py spells out.
    MISSING = errors.MISSING
    CORRUPT = "corrupt"


class AttemptStatus(StrEnum):
    OPEN = "open"
    COMPLETED = "completed"
    SUPERSEDED = "superseded"
    FAILED = "failed"


class LeaseEnd(StrEnum):
    """How a lease ended. A request whose job has another lease now hears that it
    was ``SUPERSEDED``, however its own lease ended."""

    EXPIRED = "expired"
    SUPERSEDED = "superseded"
    RELEASED = "released"
    FAILED = "failed"
    COMPLETED = "completed"


DOCUMENT_EXTRACTION = "document_extraction"
type JobType = Literal["document_extraction"]


@dataclass(frozen=True, slots=True)
class NewFile:
    id: UUID
    storage_key: str
    sha256: bytes
    size_bytes: int
    original_filename: str
    declared_content_type: str


@dataclass(frozen=True, slots=True)
class StoredFile:
    """``updated_at`` is the version it was read at: every change moves it on."""

    id: UUID
    storage_key: str
    storage_state: StorageState
    sha256: bytes
    size_bytes: int
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class NewJob:
    id: UUID
    file_id: UUID
    account_hint_id: UUID | None
    language: str | None
    queued_at: datetime
    duplicate_of_id: UUID | None


@dataclass(frozen=True, slots=True)
class LeasedJob:
    """What a claim hands out of a job, and of its file."""

    job_type: JobType
    language: str | None
    file_id: UUID
    storage_key: str
    sha256: bytes
    size_bytes: int


@dataclass(frozen=True, slots=True)
class Attempt:
    id: UUID
    attempt_no: int


@dataclass(frozen=True, slots=True)
class HeldJob:
    """A job locked for a request of its lease's holder, with its file."""

    id: UUID
    owner_id: OwnerId
    stage: ImportStage
    current_lease_id: UUID | None
    technical_failures: int
    revision: int
    account_hint_id: UUID | None
    language: str | None
    file: StoredFile


@dataclass(frozen=True, slots=True)
class Lease:
    """``end_digest`` and ``end_response`` are the stored end of a ``complete``,
    ``fail`` or ``release``."""

    id: UUID
    attempt_id: UUID | None
    inference_location: str | None
    expires_at: datetime
    duration: timedelta
    end_reason: str | None
    end_digest: bytes | None
    end_response: dict[str, object] | None


@dataclass(frozen=True, slots=True)
class ReviewedImport:
    """An import locked for a change of its owner's review."""

    file_id: UUID
    stage: ImportStage
    revision: int
    attempt_id: UUID | None


@dataclass(frozen=True, slots=True)
class Import:
    id: UUID
    stage: ImportStage
    revision: int
    # The attempt whose items the owner sees: none while the import waits for its
    # first claim, or for the claim that extracts it again.
    attempt_id: UUID | None
    account_id: UUID | None
    language: str | None
    original_filename: str
    duplicate_of_id: UUID | None
    failure_reason: str | None
    failure_detail: str | None
    committed_at: datetime | None
    # How many items the commit created, linked and skipped.
    commit_result: dict[str, int] | None
    queued_at: datetime
    lease_expires_at: datetime | None
    # Its current attempt has completed: it waits for the API, not an extractor.
    extracted: bool
    chunks_saved: int
    detected_format: str | None
    file: StoredFile


_FILE_COLUMNS = (
    stored_files.c.id,
    stored_files.c.storage_key,
    stored_files.c.storage_state,
    stored_files.c.sha256,
    stored_files.c.size_bytes,
    stored_files.c.updated_at,
)
_LABELLED_FILE_COLUMNS = tuple(
    column.label(f"file_{column.name}") for column in _FILE_COLUMNS
)
# With the job's lease, which says whether an extractor holds the job now.
_IMPORTS = (
    select(
        import_jobs.c.id,
        import_jobs.c.stage,
        import_jobs.c.revision,
        import_jobs.c.current_attempt_id,
        import_jobs.c.account_hint_id,
        import_jobs.c.language,
        stored_files.c.original_filename,
        import_jobs.c.duplicate_of_id,
        import_jobs.c.failure_reason,
        import_jobs.c.failure_detail,
        import_jobs.c.committed_at,
        import_jobs.c.commit_result,
        import_jobs.c.queued_at,
        job_leases.c.expires_at.label("lease_expires_at"),
        (import_attempts.c.status == AttemptStatus.COMPLETED).label("extracted"),
        select(func.count())
        .where(import_chunks.c.attempt_id == import_jobs.c.current_attempt_id)
        .scalar_subquery()
        .label("chunks_saved"),
        stored_files.c.detected_format,
        *_LABELLED_FILE_COLUMNS,
    )
    .join(stored_files, stored_files.c.id == import_jobs.c.file_id)
    .outerjoin(job_leases, job_leases.c.id == import_jobs.c.current_lease_id)
    .outerjoin(
        import_attempts, import_attempts.c.id == import_jobs.c.current_attempt_id
    )
)


async def upsert_file(
    session: AsyncSession, owner: OwnerId, new: NewFile
) -> StoredFile:
    """Insert the owner's file as ``pending``, or touch the one with its SHA-256, so
    a sweep leaves it alone. The unique index serialises two uploads of it."""
    found = (
        await session.execute(
            upsert(stored_files)
            .values(
                owner_id=owner,
                id=new.id,
                storage_key=new.storage_key,
                storage_state=StorageState.PENDING,
                sha256=new.sha256,
                size_bytes=new.size_bytes,
                original_filename=new.original_filename,
                declared_content_type=new.declared_content_type,
            )
            .on_conflict_do_update(
                index_elements=["owner_id", "sha256"],
                set_={"updated_at": func.clock_timestamp()},
            )
            .returning(*_FILE_COLUMNS)
        )
    ).one()
    return _stored_file(found)


async def mark_stored(session: AsyncSession, file_id: UUID, *, put: bool) -> bool:
    """Mark the file stored, which locks it, so two uploads of one file queue their
    imports in turn. An upload that ``put`` no bytes may do so only while the file
    is still stored: a download or a verify may have found its object gone since.
    Returns whether it was marked."""
    query = update(stored_files).where(stored_files.c.id == file_id)
    if not put:
        query = query.where(stored_files.c.storage_state == StorageState.STORED)
    marked = await session.scalar(
        query.values(
            storage_state=StorageState.STORED, updated_at=func.clock_timestamp()
        ).returning(stored_files.c.id)
    )
    return marked is not None


async def change_file_state(
    session: AsyncSession, seen: StoredFile, state: StorageState
) -> bool:
    """Change the file as ``seen``, unless something changed it since, such as an
    upload that stored it again. Returns whether it changed."""
    changed = await session.scalar(
        update(stored_files)
        .where(
            stored_files.c.id == seen.id,
            stored_files.c.updated_at == seen.updated_at,
        )
        .values(storage_state=state, updated_at=func.clock_timestamp())
        .returning(stored_files.c.id)
    )
    return changed is not None


async def earliest_import_of(session: AsyncSession, file_id: UUID) -> UUID | None:
    return await session.scalar(
        select(import_jobs.c.id)
        .where(import_jobs.c.file_id == file_id)
        .order_by(import_jobs.c.queued_at, import_jobs.c.id)
        .limit(1)
    )


async def insert_job(session: AsyncSession, owner: OwnerId, job: NewJob) -> None:
    await session.execute(
        import_jobs.insert().values(
            owner_id=owner,
            id=job.id,
            job_type=DOCUMENT_EXTRACTION,
            file_id=job.file_id,
            account_hint_id=job.account_hint_id,
            language=job.language,
            stage=ImportStage.QUEUED,
            queued_at=job.queued_at,
            next_claim_at=job.queued_at,
            duplicate_of_id=job.duplicate_of_id,
        )
    )


async def fail_open_jobs(
    session: AsyncSession, file_id: UUID, reason: ImportFailureReason, detail: str
) -> None:
    """Fail the file's open jobs, then end every lease and attempt of its failed
    jobs that is still open, so no extractor goes on with one.

    The later statements find those jobs in the database, however many a file has,
    and each sees what committed before it ran: a lease that a claim made just
    before the jobs were locked ends too. The storage commands have no API clock,
    so a lease ends at the database's time.
    """
    await session.execute(
        update(import_jobs)
        .where(import_jobs.c.file_id == file_id, import_jobs.c.stage.in_(OPEN_STAGES))
        .values(
            stage=ImportStage.FAILED,
            failure_reason=reason,
            failure_detail=detail,
            current_lease_id=None,
        )
    )
    failed_jobs = select(import_jobs.c.id).where(
        import_jobs.c.file_id == file_id, import_jobs.c.stage == ImportStage.FAILED
    )
    await session.execute(
        update(job_leases)
        .where(job_leases.c.job_id.in_(failed_jobs), job_leases.c.ended_at.is_(None))
        .values(ended_at=func.now(), end_reason=LeaseEnd.FAILED)
    )
    await session.execute(
        update(import_attempts)
        .where(
            import_attempts.c.job_id.in_(failed_jobs),
            import_attempts.c.status == AttemptStatus.OPEN,
        )
        .values(status=AttemptStatus.FAILED)
    )


async def lock_leased_job(
    session: AsyncSession, job_id: UUID, lease_id: UUID
) -> LeasedJob | None:
    """Lock the job if it is still open, still under this lease, and its original
    still stored. Between the claim's two transactions a download or a verify can
    find the original gone and fail the job: then it is ``None``."""
    found = (
        await session.execute(
            select(
                import_jobs.c.job_type,
                import_jobs.c.language,
                stored_files.c.id,
                stored_files.c.storage_key,
                stored_files.c.sha256,
                stored_files.c.size_bytes,
            )
            .join(stored_files, stored_files.c.id == import_jobs.c.file_id)
            .where(
                import_jobs.c.id == job_id,
                import_jobs.c.current_lease_id == lease_id,
                import_jobs.c.stage.in_(OPEN_STAGES),
                stored_files.c.storage_state == StorageState.STORED,
            )
            .with_for_update(of=import_jobs, key_share=True)
        )
    ).one_or_none()
    if found is None:
        return None
    return LeasedJob(
        job_type=found.job_type,
        language=found.language,
        file_id=found.id,
        storage_key=found.storage_key,
        sha256=found.sha256,
        size_bytes=found.size_bytes,
    )


async def resume_or_start_attempt(
    session: AsyncSession,
    owner: OwnerId,
    job_id: UUID,
    file_id: UUID,
    lease_id: UUID,
    started_at: datetime,
    versions: ExtractorVersions,
) -> Attempt:
    """The job's open attempt if the same versions made it, or else a new one,
    which supersedes it. The job and the lease then name the attempt."""
    key = checkpoint_key(versions)
    found = (
        await session.execute(
            select(
                import_attempts.c.id,
                import_attempts.c.attempt_no,
                import_attempts.c.checkpoint_key,
            ).where(
                import_attempts.c.job_id == job_id,
                import_attempts.c.status == AttemptStatus.OPEN,
            )
        )
    ).one_or_none()
    if found is not None and found.checkpoint_key == key:
        attempt = Attempt(found.id, found.attempt_no)
    else:
        attempt = await _start_attempt(
            session, owner, job_id, file_id, started_at, versions, key
        )
    await session.execute(
        update(import_jobs)
        .where(import_jobs.c.id == job_id)
        .values(current_attempt_id=attempt.id)
    )
    await session.execute(
        update(job_leases)
        .where(job_leases.c.id == lease_id)
        .values(attempt_id=attempt.id)
    )
    return attempt


async def _start_attempt(
    session: AsyncSession,
    owner: OwnerId,
    job_id: UUID,
    file_id: UUID,
    started_at: datetime,
    versions: ExtractorVersions,
    key: bytes,
) -> Attempt:
    await session.execute(
        update(import_attempts)
        .where(
            import_attempts.c.job_id == job_id,
            import_attempts.c.status == AttemptStatus.OPEN,
        )
        .values(status=AttemptStatus.SUPERSEDED)
    )
    latest: int = (
        await session.execute(
            select(func.coalesce(func.max(import_attempts.c.attempt_no), 0)).where(
                import_attempts.c.job_id == job_id
            )
        )
    ).scalar_one()
    attempt = Attempt(new_id(), latest + 1)
    await session.execute(
        import_attempts.insert().values(
            owner_id=owner,
            id=attempt.id,
            job_id=job_id,
            attempt_no=attempt.attempt_no,
            file_id=file_id,
            status=AttemptStatus.OPEN,
            started_at=started_at,
            checkpoint_key=key,
            **asdict(versions),
        )
    )
    return attempt


async def fail_leased_job(
    session: AsyncSession,
    job_id: UUID,
    lease_id: UUID,
    ended_at: datetime,
    reason: ImportFailureReason,
    detail: str,
) -> None:
    """End the job's lease as failed, and fail the job and its open attempt."""
    await end_lease(session, lease_id, ended_at, LeaseEnd.FAILED)
    await session.execute(
        update(import_jobs)
        .where(import_jobs.c.id == job_id)
        .values(
            stage=ImportStage.FAILED,
            failure_reason=reason,
            failure_detail=detail,
            current_lease_id=None,
        )
    )
    await session.execute(
        update(import_attempts)
        .where(
            import_attempts.c.job_id == job_id,
            import_attempts.c.status == AttemptStatus.OPEN,
        )
        .values(status=AttemptStatus.FAILED)
    )


async def lock_file(session: AsyncSession, file_id: UUID) -> StorageState:
    """Lock the file before any of its jobs: marking it missing or corrupt locks the
    file, then every open job of it. Returns the state it is locked in."""
    state = (
        await session.execute(
            select(stored_files.c.storage_state)
            .where(stored_files.c.id == file_id)
            .with_for_update(key_share=True)
        )
    ).scalar_one()
    return StorageState(state)


async def file_of_job(session: AsyncSession, job_id: UUID) -> UUID:
    """The stored file a job imports, which never changes."""
    file_id: UUID = (
        await session.execute(
            select(import_jobs.c.file_id).where(import_jobs.c.id == job_id)
        )
    ).scalar_one()
    return file_id


async def lock_job(session: AsyncSession, job_id: UUID) -> HeldJob:
    """Lock the job before its lease is read, so the lease can't change between the
    read and the request's writes. Its lease names it, so it exists."""
    found = (
        await session.execute(
            select(
                import_jobs.c.id,
                import_jobs.c.owner_id,
                import_jobs.c.stage,
                import_jobs.c.current_lease_id,
                import_jobs.c.technical_failures,
                import_jobs.c.revision,
                import_jobs.c.account_hint_id,
                import_jobs.c.language,
                *_LABELLED_FILE_COLUMNS,
            )
            .join(stored_files, stored_files.c.id == import_jobs.c.file_id)
            .where(import_jobs.c.id == job_id)
            .with_for_update(of=import_jobs, key_share=True)
        )
    ).one()
    return HeldJob(
        id=job_id,
        owner_id=OwnerId(found.owner_id),
        stage=ImportStage(found.stage),
        current_lease_id=found.current_lease_id,
        technical_failures=found.technical_failures,
        revision=found.revision,
        account_hint_id=found.account_hint_id,
        language=found.language,
        file=_labelled_file(found),
    )


async def find_lease(session: AsyncSession, lease_id: UUID) -> Lease:
    found = (
        await session.execute(
            select(
                job_leases.c.attempt_id,
                import_attempts.c.inference_location,
                job_leases.c.expires_at,
                job_leases.c.duration_seconds,
                job_leases.c.end_reason,
                job_leases.c.end_digest,
                job_leases.c.end_response,
            )
            .outerjoin(import_attempts, import_attempts.c.id == job_leases.c.attempt_id)
            .where(job_leases.c.id == lease_id)
        )
    ).one()
    return Lease(
        id=lease_id,
        attempt_id=found.attempt_id,
        inference_location=found.inference_location,
        expires_at=found.expires_at,
        duration=timedelta(seconds=found.duration_seconds),
        end_reason=found.end_reason,
        end_digest=found.end_digest,
        end_response=found.end_response,
    )


async def extend_lease(
    session: AsyncSession, lease_id: UUID, expires_at: datetime
) -> None:
    await session.execute(
        update(job_leases)
        .where(job_leases.c.id == lease_id)
        .values(expires_at=expires_at)
    )


async def end_lease(
    session: AsyncSession, lease_id: UUID, ended_at: datetime, reason: LeaseEnd
) -> None:
    """A lease ends once: one that has ended keeps its end."""
    await session.execute(
        update(job_leases)
        .where(job_leases.c.id == lease_id, job_leases.c.ended_at.is_(None))
        .values(ended_at=ended_at, end_reason=reason)
    )


async def store_end(
    session: AsyncSession, lease_id: UUID, digest: bytes, response: dict[str, object]
) -> None:
    """The request that ended the lease and its answer, for a repeat to get again."""
    await session.execute(
        update(job_leases)
        .where(job_leases.c.id == lease_id)
        .values(end_digest=digest, end_response=response)
    )


async def advance_stage(
    session: AsyncSession, job_id: UUID, stage: ImportStage
) -> None:
    await session.execute(
        update(import_jobs).where(import_jobs.c.id == job_id).values(stage=stage)
    )


async def record_progress(
    session: AsyncSession, job_id: UUID, lease_id: UUID, stage: ImportStage
) -> None:
    """A saved chunk: its lease made progress, so its expiry costs no retry, and the
    count of consecutive technical failures starts again."""
    await session.execute(
        update(job_leases).where(job_leases.c.id == lease_id).values(progressed=True)
    )
    await session.execute(
        update(import_jobs)
        .where(import_jobs.c.id == job_id)
        .values(stage=stage, technical_failures=0)
    )


async def complete_attempt(
    session: AsyncSession,
    attempt_id: UUID,
    finished_at: datetime,
    record: dict[str, object],
) -> None:
    """``record`` is what the attempt keeps of its results: coverage, usage and
    sections."""
    await session.execute(
        update(import_attempts)
        .where(import_attempts.c.id == attempt_id)
        .values(status=AttemptStatus.COMPLETED, finished_at=finished_at, **record)
    )


async def record_detected_format(
    session: AsyncSession, file_id: UUID, detected_format: str
) -> None:
    await session.execute(
        update(stored_files)
        .where(stored_files.c.id == file_id)
        .values(detected_format=detected_format, updated_at=func.clock_timestamp())
    )


async def draft_before(session: AsyncSession, attempt_id: UUID) -> UUID | None:
    """The latest completed attempt of the same job before this one, if there is
    one: a job that is extracted once has none."""
    this = import_attempts.alias("this")
    return await session.scalar(
        select(import_attempts.c.id)
        .join(this, this.c.job_id == import_attempts.c.job_id)
        .where(
            this.c.id == attempt_id,
            import_attempts.c.attempt_no < this.c.attempt_no,
            import_attempts.c.status == AttemptStatus.COMPLETED,
        )
        .order_by(import_attempts.c.attempt_no.desc())
        .limit(1)
    )


async def move_to_review(session: AsyncSession, job_id: UUID, revision: int) -> None:
    """Checked, with no lease, and waiting for its owner to review it at
    ``revision``. No claim takes a job in review."""
    await session.execute(
        update(import_jobs)
        .where(import_jobs.c.id == job_id)
        .values(stage=ImportStage.REVIEW, current_lease_id=None, revision=revision)
    )


async def extract_again(
    session: AsyncSession, import_id: UUID, next_claim_at: datetime
) -> None:
    """Back in the queue as if just uploaded. Its completed attempt is no longer the
    current one, so the import has no items and no saved chunks until the next claim
    starts another."""
    await session.execute(
        update(import_jobs)
        .where(import_jobs.c.id == import_id)
        .values(
            stage=ImportStage.QUEUED,
            next_claim_at=next_claim_at,
            technical_failures=0,
            current_attempt_id=None,
        )
    )


async def lock_import(session: AsyncSession, import_id: UUID) -> ReviewedImport | None:
    """Lock the owner's import first, so the changes of its review take turns."""
    found = (
        await session.execute(
            select(
                import_jobs.c.file_id,
                import_jobs.c.stage,
                import_jobs.c.revision,
                import_jobs.c.current_attempt_id,
            )
            .where(import_jobs.c.id == import_id)
            .with_for_update(key_share=True)
        )
    ).one_or_none()
    if found is None:
        return None
    return ReviewedImport(
        file_id=found.file_id,
        stage=ImportStage(found.stage),
        revision=found.revision,
        attempt_id=found.current_attempt_id,
    )


async def record_revision(
    session: AsyncSession, import_id: UUID, revision: int
) -> None:
    await session.execute(
        update(import_jobs)
        .where(import_jobs.c.id == import_id)
        .values(revision=revision)
    )


async def record_commit(
    session: AsyncSession,
    import_id: UUID,
    committed_at: datetime,
    commit_result: Mapping[str, int],
) -> None:
    """No review and no other commit changes the import from here on."""
    await session.execute(
        update(import_jobs)
        .where(import_jobs.c.id == import_id)
        .values(
            stage=ImportStage.COMMITTED,
            committed_at=committed_at,
            commit_result=dict(commit_result),
        )
    )


async def record_technical_failure(
    session: AsyncSession, job_id: UUID, failures: int, code: str
) -> None:
    await session.execute(
        update(import_jobs)
        .where(import_jobs.c.id == job_id)
        .values(technical_failures=failures, last_failure_code=code)
    )


async def requeue_job(
    session: AsyncSession, job_id: UUID, next_claim_at: datetime | None = None
) -> None:
    """Back in the queue, with no lease, claimable from ``next_claim_at``, or in its
    place in the queue without one. Its open attempt stays, with whatever it
    saved."""
    requeued = update(import_jobs).where(import_jobs.c.id == job_id)
    if next_claim_at is not None:
        requeued = requeued.values(next_claim_at=next_claim_at)
    await session.execute(
        requeued.values(stage=ImportStage.QUEUED, current_lease_id=None)
    )


async def find_import(session: AsyncSession, import_id: UUID) -> Import | None:
    found = (
        await session.execute(_IMPORTS.where(import_jobs.c.id == import_id))
    ).one_or_none()
    return None if found is None else _import(found)


async def list_imports(
    session: AsyncSession,
    *,
    account_id: UUID | None,
    stage: ImportStage | None,
    after: tuple[datetime, UUID] | None,
    limit: int,
    now: datetime,
) -> list[Import]:
    """Up to ``limit + 1`` imports after ``after``, in (queued_at, id) order. A
    ``stage`` matches the stage an owner sees at ``now``."""
    query: Select[*tuple[Any, ...]] = _IMPORTS
    if account_id is not None:
        query = query.where(import_jobs.c.account_hint_id == account_id)
    if stage is not None:
        query = query.where(_shown_as(stage, now))
    if after is not None:
        query = query.where(
            tuple_(import_jobs.c.queued_at, import_jobs.c.id) > tuple_(*after)
        )
    query = query.order_by(import_jobs.c.queued_at, import_jobs.c.id).limit(limit + 1)
    return [_import(row) for row in await session.execute(query)]


def _shown_as(stage: ImportStage, now: datetime) -> ColumnElement[bool]:
    """``core.stages.public_stage``, as a condition: a job in a leased stage that no
    live lease holds, and whose attempt hasn't completed, is shown as queued."""
    unheld = and_(
        import_jobs.c.stage.in_(LEASED_STAGES),
        or_(job_leases.c.expires_at.is_(None), job_leases.c.expires_at <= now),
        import_attempts.c.status.is_distinct_from(AttemptStatus.COMPLETED),
    )
    if stage == ImportStage.QUEUED:
        return or_(import_jobs.c.stage == stage, unheld)
    return and_(import_jobs.c.stage == stage, not_(unheld))


async def delete_stale_pending(session: AsyncSession, cutoff: datetime) -> list[str]:
    """Delete the pending files nothing touched since ``cutoff``. Returns their keys."""
    deleted = await session.scalars(
        delete(stored_files)
        .where(
            stored_files.c.storage_state == StorageState.PENDING,
            stored_files.c.updated_at < cutoff,
        )
        .returning(stored_files.c.storage_key)
    )
    return list(deleted)


async def storage_keys(session: AsyncSession) -> set[str]:
    return set(await session.scalars(select(stored_files.c.storage_key)))


async def files_to_verify(session: AsyncSession) -> list[StoredFile]:
    """Every file whose object should exist, or might be back."""
    found = await session.execute(
        select(*_FILE_COLUMNS).where(
            stored_files.c.storage_state != StorageState.PENDING
        )
    )
    return [_stored_file(row) for row in found]


# The columns of a Core table are untyped, so a row's values are Any.
def _stored_file(row: Row[*tuple[Any, ...]]) -> StoredFile:
    return StoredFile(
        id=row.id,
        storage_key=row.storage_key,
        storage_state=StorageState(row.storage_state),
        sha256=row.sha256,
        size_bytes=row.size_bytes,
        updated_at=row.updated_at,
    )


def _import(row: Row[*tuple[Any, ...]]) -> Import:
    return Import(
        id=row.id,
        stage=ImportStage(row.stage),
        revision=row.revision,
        attempt_id=row.current_attempt_id,
        account_id=row.account_hint_id,
        language=row.language,
        original_filename=row.original_filename,
        duplicate_of_id=row.duplicate_of_id,
        failure_reason=row.failure_reason,
        failure_detail=row.failure_detail,
        committed_at=_utc(row.committed_at),
        commit_result=row.commit_result,
        queued_at=row.queued_at.astimezone(UTC),
        lease_expires_at=row.lease_expires_at,
        extracted=bool(row.extracted),
        chunks_saved=row.chunks_saved,
        detected_format=row.detected_format,
        file=_labelled_file(row),
    )


def _utc(moment: datetime | None) -> datetime | None:
    """psycopg reads a time in the session's time zone. The API writes UTC."""
    return None if moment is None else moment.astimezone(UTC)


def _labelled_file(row: Row[*tuple[Any, ...]]) -> StoredFile:
    return StoredFile(
        id=row.file_id,
        storage_key=row.file_storage_key,
        storage_state=StorageState(row.file_storage_state),
        sha256=row.file_sha256,
        size_bytes=row.file_size_bytes,
        updated_at=row.file_updated_at,
    )

"""Queries on stored files and import jobs, in the caller's owner transaction."""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import Row, Select, delete, func, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncSession

from src.common import errors
from src.common.ids import OwnerId, new_id
from src.imports.tables import import_attempts, import_jobs, job_leases, stored_files


class StorageState(StrEnum):
    PENDING = "pending"
    STORED = "stored"
    # The same word as a field reason, which only common/errors.py spells out.
    MISSING = errors.MISSING
    CORRUPT = "corrupt"


class ImportStage(StrEnum):
    QUEUED = "queued"
    READING = "reading"
    EXTRACTING = "extracting"
    CHECKING = "checking"
    REVIEW = "review"
    COMMITTED = "committed"
    FAILED = "failed"


class AttemptStatus(StrEnum):
    OPEN = "open"
    FAILED = "failed"


class LeaseEnd(StrEnum):
    FAILED = "failed"


# The stages of a job whose extraction hasn't finished.
OPEN_STAGES = (
    ImportStage.QUEUED,
    ImportStage.READING,
    ImportStage.EXTRACTING,
    ImportStage.CHECKING,
)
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
class Import:
    id: UUID
    stage: ImportStage
    account_id: UUID | None
    language: str | None
    original_filename: str
    duplicate_of_id: UUID | None
    failure_reason: str | None
    failure_detail: str | None
    queued_at: datetime
    file: StoredFile


_FILE_COLUMNS = (
    stored_files.c.id,
    stored_files.c.storage_key,
    stored_files.c.storage_state,
    stored_files.c.sha256,
    stored_files.c.size_bytes,
    stored_files.c.updated_at,
)
_IMPORTS = select(
    import_jobs.c.id,
    import_jobs.c.stage,
    import_jobs.c.account_hint_id,
    import_jobs.c.language,
    stored_files.c.original_filename,
    import_jobs.c.duplicate_of_id,
    import_jobs.c.failure_reason,
    import_jobs.c.failure_detail,
    import_jobs.c.queued_at,
    *(column.label(f"file_{column.name}") for column in _FILE_COLUMNS),
).join(stored_files, stored_files.c.id == import_jobs.c.file_id)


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
    session: AsyncSession, file_id: UUID, reason: str, detail: str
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


async def start_attempt(
    session: AsyncSession,
    owner: OwnerId,
    job_id: UUID,
    file_id: UUID,
    lease_id: UUID,
    started_at: datetime,
) -> Attempt:
    """A new open attempt of the job, which the job and the lease then name."""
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
        )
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


async def fail_leased_job(
    session: AsyncSession,
    job_id: UUID,
    lease_id: UUID,
    ended_at: datetime,
    reason: str,
    detail: str,
) -> None:
    """End the job's lease as failed, and fail the job."""
    await session.execute(
        update(job_leases)
        .where(job_leases.c.id == lease_id)
        .values(ended_at=ended_at, end_reason=LeaseEnd.FAILED)
    )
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
) -> list[Import]:
    """Up to ``limit + 1`` imports after ``after``, in (queued_at, id) order."""
    query: Select[*tuple[Any, ...]] = _IMPORTS
    if account_id is not None:
        query = query.where(import_jobs.c.account_hint_id == account_id)
    if stage is not None:
        query = query.where(import_jobs.c.stage == stage)
    if after is not None:
        query = query.where(
            tuple_(import_jobs.c.queued_at, import_jobs.c.id) > tuple_(*after)
        )
    query = query.order_by(import_jobs.c.queued_at, import_jobs.c.id).limit(limit + 1)
    return [_import(row) for row in await session.execute(query)]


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
        account_id=row.account_hint_id,
        language=row.language,
        original_filename=row.original_filename,
        duplicate_of_id=row.duplicate_of_id,
        failure_reason=row.failure_reason,
        failure_detail=row.failure_detail,
        # psycopg reads it in the session's time zone. The API writes UTC.
        queued_at=row.queued_at.astimezone(UTC),
        file=StoredFile(
            id=row.file_id,
            storage_key=row.file_storage_key,
            storage_state=StorageState(row.file_storage_state),
            sha256=row.file_sha256,
            size_bytes=row.file_size_bytes,
            updated_at=row.file_updated_at,
        ),
    )

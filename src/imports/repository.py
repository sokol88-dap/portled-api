"""Queries on stored files and import jobs, in the caller's owner transaction."""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import Row, Select, delete, func, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncSession

from src.common import errors
from src.common.ids import OwnerId
from src.imports.tables import import_jobs, stored_files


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


# The stages of a job whose extraction hasn't finished.
OPEN_STAGES = (
    ImportStage.QUEUED,
    ImportStage.READING,
    ImportStage.EXTRACTING,
    ImportStage.CHECKING,
)
DOCUMENT_EXTRACTION = "document_extraction"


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
    await session.execute(
        update(import_jobs)
        .where(import_jobs.c.file_id == file_id, import_jobs.c.stage.in_(OPEN_STAGES))
        .values(stage=ImportStage.FAILED, failure_reason=reason, failure_detail=detail)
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

"""``storage sweep`` and ``storage verify`` (docs/operations.md#storage-commands).

Both run as ``portled_migrator``, which alone may list users, and go through each
owner's files in that owner's context.
"""

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import TIMESTAMP, func, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.service import list_users
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from src.imports import repository
from src.imports.object_store import ORIGINALS_ROOT, OriginalStore, owner_of
from src.imports.repository import StorageState, StoredFile
from src.imports.service import mark_unavailable


@dataclass(frozen=True, slots=True)
class SweepCounts:
    pending_files: int
    objects_without_a_file: int


@dataclass(frozen=True, slots=True)
class VerifyCounts:
    checked: int
    missing: int
    corrupt: int
    restored: int


async def grace_cutoff(uow: UnitOfWork, older_than: timedelta) -> datetime:
    """By the database's clock, which sets every file's ``updated_at``. In UTC: in
    the session's own zone, an hour back can be the same instant across a change of
    clocks, and psycopg reads a time in that zone."""
    async with uow.system_transaction() as session:
        clock = type_coerce(func.clock_timestamp(), TIMESTAMP(timezone=True))
        now = (await session.execute(select(clock))).scalar_one()
    return now.astimezone(UTC) - older_than


async def sweep(uow: UnitOfWork, store: OriginalStore, cutoff: datetime) -> SweepCounts:
    """Delete the pending files nothing touched since ``cutoff``, each row before its
    object, then the objects older than ``cutoff`` that have no row.

    The rows go under the condition on ``updated_at``, so an upload that touched one
    after the cutoff keeps both it and its object.
    """
    pending = 0
    for owner in await _owners(uow):
        async with uow.owner_transaction(owner) as session:
            deleted = await repository.delete_stale_pending(session, cutoff)
        for key in deleted:
            await store.delete(key)
        pending += len(deleted)
    return SweepCounts(pending, await _sweep_objects(uow, store, cutoff))


async def _sweep_objects(
    uow: UnitOfWork, store: OriginalStore, cutoff: datetime
) -> int:
    """Delete the originals older than ``cutoff`` that no file names.

    Every owner's originals are listed, also those of an owner the database lacks,
    as after a restore of a database older than the bucket. The rows are read
    after the listing: an upload writes its row before its object, so a row of any
    object listed is already there.
    """
    aged: dict[OwnerId, list[str]] = {}
    async for listed in store.keys(ORIGINALS_ROOT):
        owner = owner_of(listed.key)
        if owner is not None and listed.last_modified < cutoff:
            aged.setdefault(owner, []).append(listed.key)
    deleted = 0
    for owner, keys in aged.items():
        async with uow.owner_transaction(owner) as session:
            known = await repository.storage_keys(session)
        for key in keys:
            if key not in known:
                await store.delete(key)
                deleted += 1
    return deleted


async def verify(uow: UnitOfWork, store: OriginalStore, *, deep: bool) -> VerifyCounts:
    """Mark each file whose object is missing or different, failing its open imports,
    and store again each one whose object is back and right.

    ``deep`` reads every object's SHA-256. A missing or corrupt file's is always
    read, so a corrupt file never goes back to stored on its size alone. A file
    that changed since it was read, as when an upload stored it again, is left to
    the next run. The counts say what is missing or corrupt now, also what was
    before this run, and what this run stored again.
    """
    checked = restored = 0
    unavailable: dict[StorageState, int] = dict.fromkeys(StorageState, 0)
    for owner in await _owners(uow):
        async with uow.owner_transaction(owner) as session:
            files = await repository.files_to_verify(session)
        checked += len(files)
        for stored in files:
            read = deep or stored.storage_state != StorageState.STORED
            state = await _object_state(store, stored, read_bytes=read)
            if state != stored.storage_state:
                async with uow.owner_transaction(owner) as session:
                    if not await _record(session, stored, state):
                        continue
                if state == StorageState.STORED:
                    restored += 1
            if state != StorageState.STORED:
                unavailable[state] += 1
    return VerifyCounts(
        checked,
        missing=unavailable[StorageState.MISSING],
        corrupt=unavailable[StorageState.CORRUPT],
        restored=restored,
    )


async def _record(session: AsyncSession, seen: StoredFile, state: StorageState) -> bool:
    if state == StorageState.STORED:
        return await repository.change_file_state(session, seen, state)
    return await mark_unavailable(session, seen, state)


async def _object_state(
    store: OriginalStore, stored: StoredFile, *, read_bytes: bool
) -> StorageState:
    found = await store.head(stored.storage_key)
    if found is None:
        return StorageState.MISSING
    if found.size != stored.size_bytes:
        return StorageState.CORRUPT
    if not read_bytes:
        return StorageState.STORED
    opened = await store.open(stored.storage_key)
    if opened is None:
        return StorageState.MISSING
    digest = hashlib.sha256()
    async for chunk in opened:
        digest.update(chunk)
    if digest.digest() != stored.sha256:
        return StorageState.CORRUPT
    return StorageState.STORED


async def _owners(uow: UnitOfWork) -> list[OwnerId]:
    return [user.user_id for user in await list_users(uow)]

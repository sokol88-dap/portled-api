"""Intake, imports and downloads, in the caller's owner transactions.

An upload stores its original before its job: a job row is only ever inserted with
a stored file (docs/import-pipeline.md#intake-and-object-storage).
"""

import hashlib
from collections.abc import AsyncIterator
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from tempfile import TemporaryFile
from typing import BinaryIO, NoReturn
from uuid import UUID

import anyio.to_thread
from sqlalchemy.ext.asyncio import AsyncSession

from src.catalog import repository as catalog
from src.common.clock import Clock
from src.common.errors import (
    ImportNotInReview,
    NotFound,
    OriginalUnavailable,
)
from src.common.fingerprints import fingerprint
from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork
from src.imports import repository, schemas
from src.imports.core.retries import ImportFailureReason
from src.imports.core.stages import ImportStage
from src.imports.object_store import (
    CHUNK_BYTES,
    OriginalStore,
    StoredObject,
    original_key,
)
from src.imports.repository import (
    Import,
    NewFile,
    NewJob,
    StorageState,
    StoredFile,
)
from src.imports.uploads import SpooledFile
from src.ledger import idempotency
from src.ledger.core.corrections import refuse_stale_revision
from src.ledger.idempotency import KeyedRequest, Reply

# An upload is answered once its original and its job are durable.
ACCEPTED = HTTPStatus.ACCEPTED
UNAVAILABLE_DETAIL = (
    "The stored original is missing or damaged. Upload the same file again, or ask"
    " the operator to restore it."
)
_UNAVAILABLE_STATES = (StorageState.MISSING, StorageState.CORRUPT)


class _FileChanged(Exception):
    """Between an upload's two transactions, a sweep removed its pending file, or a
    download or verify marked its stored file missing or corrupt."""


@dataclass(frozen=True, slots=True)
class Original:
    """An original's length, and its bytes, already checked against its SHA-256.
    ``detected_format`` is the format extraction found, once it has."""

    size: int
    detected_format: str | None
    chunks: AsyncIterator[bytes]


async def upload(
    uow: UnitOfWork,
    store: OriginalStore,
    clock: Clock,
    owner: OwnerId,
    form: schemas.UploadForm,
    spooled: SpooledFile,
    idempotency_key: str | None = None,
) -> Reply:
    """Upsert the file as ``pending``, put its object unless the store has it, then
    mark it ``stored`` and queue its job in one transaction.

    A failure in between leaves a pending file for a retry or the sweep
    (docs/import-pipeline.md#storage-recovery). A retry that replays an answer
    still stores a file whose bytes it put again. If the file changed between the
    two transactions, the upload starts once more.
    """
    keyed = _keyed(form, spooled, idempotency_key)

    async def store_and_queue() -> Reply:
        stored = await _upsert_file(uow, owner, form, spooled)
        # A file the database calls stored may have lost its object, unnoticed, or
        # got other bytes of the same size from a bad restore.
        put = stored.storage_state != StorageState.STORED or await store.head(
            stored.storage_key
        ) != StoredObject(spooled.size, spooled.sha256)
        if put:
            await store.put(
                stored.storage_key, spooled.file, spooled.size, spooled.sha256
            )
        async with uow.owner_transaction(owner) as session:
            if not await repository.mark_stored(session, stored.id, put=put):
                raise _FileChanged()
            replayed = await idempotency.claim(session, owner, keyed)
            if replayed is not None:
                return replayed
            reply = await _queue(session, owner, stored.id, form, clock)
            await idempotency.record(session, owner, keyed, reply)
        return reply

    try:
        return await store_and_queue()
    except _FileChanged:
        return await store_and_queue()


async def _upsert_file(
    uow: UnitOfWork, owner: OwnerId, form: schemas.UploadForm, spooled: SpooledFile
) -> StoredFile:
    async with uow.owner_transaction(owner) as session:
        if (
            form.account_id is not None
            and await catalog.find_account(session, form.account_id) is None
        ):
            raise NotFound()
        file_id = new_id()
        return await repository.upsert_file(
            session,
            owner,
            NewFile(
                id=file_id,
                storage_key=original_key(owner, file_id),
                sha256=spooled.sha256,
                size_bytes=spooled.size,
                original_filename=spooled.filename,
                declared_content_type=spooled.content_type,
            ),
        )


async def _queue(
    session: AsyncSession,
    owner: OwnerId,
    file_id: UUID,
    form: schemas.UploadForm,
    clock: Clock,
) -> Reply:
    """Under the file's lock, which ``mark_stored`` took, so of two uploads of one
    file the second finds the first one's import, and is queued after it."""
    duplicate_of_id = await repository.earliest_import_of(session, file_id)
    import_id = new_id()
    await repository.insert_job(
        session,
        owner,
        NewJob(
            id=import_id,
            file_id=file_id,
            account_hint_id=form.account_id,
            language=form.language,
            queued_at=clock.now(),
            duplicate_of_id=duplicate_of_id,
        ),
    )
    accepted = schemas.ImportAccepted(import_id=import_id, stage=ImportStage.QUEUED)
    return Reply(ACCEPTED, accepted.model_dump(mode="json"))


def _keyed(
    form: schemas.UploadForm, spooled: SpooledFile, idempotency_key: str | None
) -> KeyedRequest | None:
    """The upload's fingerprint is its file's SHA-256 with the fields it was sent
    with (docs/api.md#idempotency)."""
    if idempotency_key is None:
        return None
    body = {"sha256": spooled.sha256.hex(), **form.model_dump(mode="json")}
    return KeyedRequest("POST", "/imports", idempotency_key, fingerprint(body))


async def get_import(uow: UnitOfWork, owner: OwnerId, import_id: UUID) -> Import:
    async with uow.owner_transaction(owner) as session:
        found = await repository.find_import(session, import_id)
    if found is None:
        raise NotFound()
    return found


async def list_imports(
    uow: UnitOfWork,
    owner: OwnerId,
    filters: schemas.ImportFilters,
    after: tuple[datetime, UUID] | None,
    now: datetime,
) -> list[Import]:
    """Up to ``filters.limit + 1`` imports, so the caller can tell if more follow.
    The stage filter matches the stage shown at ``now``."""
    async with uow.owner_transaction(owner) as session:
        return await repository.list_imports(
            session,
            account_id=filters.account_id,
            stage=filters.stage,
            order=filters.order,
            after=after,
            limit=filters.limit,
            now=now,
        )


async def reextract(
    uow: UnitOfWork,
    clock: Clock,
    owner: OwnerId,
    import_id: UUID,
    request: schemas.ReextractRequest,
) -> schemas.ImportAccepted:
    """Queue an import in review to be extracted again. The next claim starts the new
    attempt, under the owner's consent at that time.

    The original is locked before its import, in the order marking it unavailable
    locks them. One that is known to be gone is refused: the job could only fail, and
    the owner's review would be lost with it.
    """
    async with uow.owner_transaction(owner) as session:
        found = await repository.find_import(session, import_id)
        if found is None:
            raise NotFound()
        storage_state = await repository.lock_file(session, found.file.id)
        job = await repository.lock_import(session, import_id)
        if job is None:
            raise NotFound()
        if job.stage != ImportStage.REVIEW:
            raise ImportNotInReview()
        refuse_stale_revision(expected=request.expected_revision, current=job.revision)
        if storage_state != StorageState.STORED:
            raise OriginalUnavailable()
        await repository.extract_again(session, import_id, clock.now())
    return schemas.ImportAccepted(import_id=import_id, stage=ImportStage.QUEUED)


async def original(
    uow: UnitOfWork, store: OriginalStore, owner: OwnerId, import_id: UUID
) -> Original:
    """The import is found under the owner's row policies before any storage call,
    so a foreign ID gets 404 (docs/security.md#file-privacy).

    An object the store doesn't have marks its file missing. One of another length
    or SHA-256 marks it corrupt. The whole object is read into a temporary file and
    checked before the response starts, so a store that fails gets a 503, a wrong
    object a 409, and no byte of a wrong one is ever sent.
    """
    found_import = await get_import(uow, owner, import_id)
    found = found_import.file
    if found.storage_state in _UNAVAILABLE_STATES:
        raise OriginalUnavailable()
    opened = await store.open(found.storage_key)
    if opened is None or opened.size != found.size_bytes:
        if opened is not None:
            await opened.aclose()
        state = StorageState.MISSING if opened is None else StorageState.CORRUPT
        await _unavailable(uow, owner, found, state)
    with ExitStack() as cleanup:
        # Unlinked as it is made: closing it deletes it.
        spool = cleanup.enter_context(TemporaryFile())
        digest = hashlib.sha256()
        try:
            async for chunk in opened:
                digest.update(chunk)
                await anyio.to_thread.run_sync(spool.write, chunk)
        finally:
            await opened.aclose()
        if digest.digest() != found.sha256:
            await _unavailable(uow, owner, found, StorageState.CORRUPT)
        await anyio.to_thread.run_sync(spool.seek, 0)
        return Original(
            found.size_bytes,
            found_import.detected_format,
            _read_out(cleanup.pop_all(), spool),
        )


async def _read_out(cleanup: ExitStack, spool: BinaryIO) -> AsyncIterator[bytes]:
    """The checked bytes. The file is deleted once they are read, or the response
    stops early."""
    with cleanup:
        while chunk := await anyio.to_thread.run_sync(spool.read, CHUNK_BYTES):
            yield chunk


async def _unavailable(
    uow: UnitOfWork, owner: OwnerId, seen: StoredFile, state: StorageState
) -> NoReturn:
    async with uow.owner_transaction(owner) as session:
        await mark_unavailable(session, seen, state)
    raise OriginalUnavailable()


async def object_state(
    store: OriginalStore, stored: StoredFile, *, read_bytes: bool
) -> StorageState:
    """What the store holds of the file: nothing, other bytes, or the right ones.
    Without ``read_bytes`` only the object's size is compared."""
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


async def mark_unavailable(
    session: AsyncSession, seen: StoredFile, state: StorageState
) -> bool:
    """Mark the file missing or corrupt and fail its imports that still need it,
    unless something changed the file since it was ``seen``. Returns whether it
    did."""
    if not await repository.change_file_state(session, seen, state):
        return False
    await repository.fail_open_jobs(
        session, seen.id, ImportFailureReason.ORIGINAL_UNAVAILABLE, UNAVAILABLE_DETAIL
    )
    return True

"""Two uploads of the same bytes by one owner, at once, over real HTTP, and a
download placed in the middle of a reupload.

Each racer is a thread, and a barrier releases them together. The race runs 20 times
and checks only the end state (docs/testing.md#concurrency-tests).
"""

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import TYPE_CHECKING, Any, BinaryIO
from uuid import UUID

import httpx2
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.common.errors import OriginalUnavailable
from src.common.ids import OwnerId
from src.config import ObjectStoreSettings
from src.db.uow import UnitOfWork
from src.imports import repository, service
from src.imports.object_store import OriginalStore, S3OriginalStore
from src.imports.storage_maintenance import grace_cutoff, sweep

if TYPE_CHECKING:
    from conftest import IdentityProvider, MakeUser, OwnerStorage, UploadDirectly

IMPORTS = "/api/v1/imports"
ME = "/api/v1/auth/me"
STATEMENT = b"date,amount\n2026-11-30,20.00\n"
RACES = 20


def upload_twice_at_once(base_url: str, headers: dict[str, str]) -> list[str]:
    barrier = threading.Barrier(2)

    def upload() -> httpx2.Response:
        barrier.wait()
        return httpx2.post(
            f"{base_url}{IMPORTS}",
            files={"file": ("statement.csv", STATEMENT)},
            headers=headers,
        )

    with ThreadPoolExecutor(2) as racers:
        racing = [racers.submit(upload) for _ in range(2)]
        responses = [racer.result() for racer in racing]
    assert [response.status_code for response in responses] == [202, 202]
    return [response.json()["import_id"] for response in responses]


def import_of(base_url: str, headers: dict[str, str], import_id: str) -> Any:
    return httpx2.get(f"{base_url}{IMPORTS}/{import_id}", headers=headers).json()


async def test_two_uploads_of_the_same_bytes_share_one_file_and_object(
    live_server: str,
    identity_provider: IdentityProvider,
    owner_storage: OwnerStorage,
) -> None:
    for race in range(RACES):
        headers = identity_provider.bearer(f"alice-{race}")
        owner = OwnerId(
            UUID(httpx2.get(f"{live_server}{ME}", headers=headers).json()["id"])
        )

        import_ids = upload_twice_at_once(live_server, headers)

        files = await owner_storage.files(owner)
        assert list(files.values()) == ["stored"], race
        assert len(await owner_storage.objects(owner)) == 1, race
        jobs = await owner_storage.jobs(owner)
        assert sorted(str(job_id) for job_id, _, _ in jobs) == sorted(import_ids)
        assert {file_id for _, file_id, _ in jobs} == set(files), race
        duplicates = {
            import_id: import_of(live_server, headers, import_id)["duplicate_of_id"]
            for import_id in import_ids
        }
        [first] = [found for found, of in duplicates.items() if of is None]
        [second] = set(import_ids) - {first}
        assert duplicates == {first: None, second: first}, race
        queued_at = {
            import_id: import_of(live_server, headers, import_id)["queued_at"]
            for import_id in import_ids
        }
        assert queued_at[first] <= queued_at[second], race


async def test_a_reupload_puts_its_bytes_when_a_download_finds_them_gone_meanwhile(
    make_user: MakeUser,
    upload_directly: UploadDirectly,
    api_uow: UnitOfWork,
    original_store: OriginalStore,
    owner_storage: OwnerStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reupload finds its file stored and its object there, so it puts nothing.
    Then the object is lost, and a download marks the file missing, before the
    reupload queues its import."""
    owner = await make_user("alice")
    lost = await upload_directly(owner, STATEMENT)
    [stored] = await owner_storage.objects(owner)
    downloaded: list[bool] = []
    mark_stored = repository.mark_stored

    async def download_first(session: AsyncSession, *args: Any, **kwargs: Any) -> Any:
        if not downloaded:
            downloaded.append(True)
            await original_store.delete(stored.key)
            with pytest.raises(OriginalUnavailable):
                await service.original(api_uow, original_store, owner, lost)
        return await mark_stored(session, *args, **kwargs)

    monkeypatch.setattr(repository, "mark_stored", download_first)

    again = await upload_directly(owner, STATEMENT)

    assert downloaded
    assert list((await owner_storage.files(owner)).values()) == ["stored"]
    assert len(await owner_storage.objects(owner)) == 1
    original = await service.original(api_uow, original_store, owner, again)
    assert b"".join([chunk async for chunk in original.chunks]) == STATEMENT


async def test_an_upload_whose_pending_file_is_swept_during_its_put_starts_again(
    make_user: MakeUser,
    upload_directly: UploadDirectly,
    api_uow: UnitOfWork,
    migrator_uow: UnitOfWork,
    original_store: OriginalStore,
    object_store: ObjectStoreSettings,
    owner_storage: OwnerStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sweep with no grace period removes the upload's pending row, and the
    object it has just put, before the upload marks the row stored."""
    owner = await make_user("alice")
    store = S3OriginalStore(object_store)
    real_put = store.put
    swept: list[bool] = []

    async def put_then_sweep(
        key: str, file: BinaryIO, size: int, sha256: bytes
    ) -> None:
        await real_put(key, file, size, sha256)
        if not swept:
            swept.append(True)
            ahead = await grace_cutoff(migrator_uow, timedelta(hours=-1))
            await sweep(migrator_uow, original_store, ahead)

    monkeypatch.setattr(store, "put", put_then_sweep)

    import_id = await upload_directly(owner, STATEMENT, store)

    assert swept
    assert list((await owner_storage.files(owner)).values()) == ["stored"]
    assert len(await owner_storage.objects(owner)) == 1
    original = await service.original(api_uow, original_store, owner, import_id)
    assert b"".join([chunk async for chunk in original.chunks]) == STATEMENT

"""``storage sweep`` and ``storage verify``, as ``portled_migrator`` on the real store
(docs/operations.md#storage-commands).

Both go through every owner of the worker's database, which holds the users of other
tests too, so each test checks its own owner's files and objects.
"""

import asyncio
import hashlib
import io
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner, Result

from src.cli.main import app
from src.common.errors import ObjectStoreUnavailable, OriginalUnavailable
from src.common.ids import OwnerId, new_id
from src.config import ObjectStoreSettings
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork
from src.imports import service
from src.imports.object_store import (
    ListedObject,
    OriginalStore,
    S3OriginalStore,
    StoredObject,
    original_key,
    originals_prefix,
)
from src.imports.storage_maintenance import grace_cutoff, sweep, verify

if TYPE_CHECKING:
    from conftest import (
        IdentityProvider,
        MakeUser,
        OpenClient,
        OwnerStorage,
        UploadDirectly,
        WorkerDatabase,
    )

IMPORTS = "/api/v1/imports"
ME = "/api/v1/auth/me"
STATEMENT = b"date,amount\n2026-11-30,20.00\n"
NOW = timedelta(0)
# A cutoff an hour ahead makes everything in the store old enough to sweep.
AHEAD = timedelta(hours=-1)


def upload(client: TestClient, headers: dict[str, str]) -> httpx2.Response:
    return client.post(
        IMPORTS, files={"file": ("statement.csv", STATEMENT)}, headers=headers
    )


async def put(store: OriginalStore, key: str, content: bytes) -> None:
    digest = hashlib.sha256(content).digest()
    await store.put(key, io.BytesIO(content), len(content), digest)


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def owner(client: TestClient, alice: dict[str, str]) -> OwnerId:
    return OwnerId(UUID(client.get(ME, headers=alice).json()["id"]))


@pytest.fixture
def failing_client(
    open_client: OpenClient, put_failing_late: OriginalStore
) -> TestClient:
    """Its puts reach the store, then fail: each leaves a pending file with its object."""
    return open_client(original_store=put_failing_late)


async def the_key(owner_storage: OwnerStorage, owner: OwnerId) -> str:
    [stored] = await owner_storage.objects(owner)
    return stored.key


async def test_the_sweep_removes_a_pending_file_and_then_its_object(
    failing_client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
    migrator_uow: UnitOfWork,
    original_store: OriginalStore,
) -> None:
    assert upload(failing_client, alice).status_code == 503
    cutoff = await grace_cutoff(migrator_uow, NOW)

    await sweep(migrator_uow, original_store, cutoff)

    assert await owner_storage.files(owner) == {}
    assert await owner_storage.objects(owner) == []


async def test_the_sweep_removes_an_object_without_a_file_and_keeps_stored_files(
    client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
    migrator_uow: UnitOfWork,
    original_store: OriginalStore,
) -> None:
    assert upload(client, alice).status_code == 202
    stored = await the_key(owner_storage, owner)
    await put(original_store, original_key(owner, new_id()), b"left behind")
    cutoff = await grace_cutoff(migrator_uow, NOW)

    await sweep(migrator_uow, original_store, cutoff)

    assert list((await owner_storage.files(owner)).values()) == ["stored"]
    assert [listed.key for listed in await owner_storage.objects(owner)] == [stored]


async def test_the_sweep_keeps_a_pending_file_an_upload_touched_after_its_cutoff(
    failing_client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
    migrator_uow: UnitOfWork,
    original_store: OriginalStore,
) -> None:
    upload(failing_client, alice)
    cutoff = await grace_cutoff(migrator_uow, NOW)
    upload(failing_client, alice)

    await sweep(migrator_uow, original_store, cutoff)

    assert list((await owner_storage.files(owner)).values()) == ["pending"]
    assert len(await owner_storage.objects(owner)) == 1


async def test_the_sweep_keeps_what_is_younger_than_the_grace_period(
    failing_client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
    migrator_uow: UnitOfWork,
    original_store: OriginalStore,
) -> None:
    upload(failing_client, alice)
    await put(original_store, original_key(owner, new_id()), b"just written")
    cutoff = await grace_cutoff(migrator_uow, timedelta(hours=1))

    await sweep(migrator_uow, original_store, cutoff)

    assert list((await owner_storage.files(owner)).values()) == ["pending"]
    assert len(await owner_storage.objects(owner)) == 2


async def test_the_sweep_keeps_an_original_uploaded_while_it_lists_the_store(
    make_user: MakeUser,
    upload_directly: UploadDirectly,
    owner_storage: OwnerStorage,
    migrator_uow: UnitOfWork,
    object_store: ObjectStoreSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The upload's row and object both arrive as the sweep starts to list the
    owner's originals, after any earlier look at the owner's rows."""
    owner = await make_user("alice")
    store = S3OriginalStore(object_store)
    real_keys = store.keys

    async def keys_after_an_upload(prefix: str) -> AsyncIterator[ListedObject]:
        if originals_prefix(owner).startswith(prefix):
            await upload_directly(owner, STATEMENT)
        async for listed in real_keys(prefix):
            yield listed

    monkeypatch.setattr(store, "keys", keys_after_an_upload)

    await sweep(migrator_uow, store, await grace_cutoff(migrator_uow, AHEAD))

    assert list((await owner_storage.files(owner)).values()) == ["stored"]
    assert len(await owner_storage.objects(owner)) == 1


async def test_the_sweep_removes_an_original_of_an_owner_the_database_lacks(
    migrator_uow: UnitOfWork, original_store: OriginalStore
) -> None:
    """As after a restore of a database older than the bucket."""
    key = original_key(OwnerId(new_id()), new_id())
    await put(original_store, key, b"left behind")

    await sweep(migrator_uow, original_store, await grace_cutoff(migrator_uow, AHEAD))

    assert await original_store.head(key) is None


async def test_verify_changes_nothing_while_the_bucket_is_missing(
    client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
    migrator_uow: UnitOfWork,
    object_store: ObjectStoreSettings,
) -> None:
    """A HEAD answers a missing bucket with the same bare 404 as a missing key."""
    import_id = upload(client, alice).json()["import_id"]
    no_bucket = object_store.model_copy(update={"bucket": f"no-such-{new_id()}"})

    with pytest.raises(ObjectStoreUnavailable):
        await verify(migrator_uow, S3OriginalStore(no_bucket), deep=False)

    assert list((await owner_storage.files(owner)).values()) == ["stored"]
    assert client.get(f"{IMPORTS}/{import_id}", headers=alice).json()["stage"] == (
        "queued"
    )


async def test_a_stale_verify_result_fails_no_import_queued_after_a_repair(
    make_user: MakeUser,
    upload_directly: UploadDirectly,
    api_uow: UnitOfWork,
    owner_storage: OwnerStorage,
    migrator_uow: UnitOfWork,
    object_store: ObjectStoreSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify finds the object missing. Before it marks the file, a download marks
    it missing and a reupload of the same bytes stores it again."""
    owner = await make_user("alice")
    lost = await upload_directly(owner, STATEMENT)
    [stored] = await owner_storage.objects(owner)
    store = S3OriginalStore(object_store)
    await store.delete(stored.key)
    repaired: list[UUID] = []
    real_head = store.head

    async def head_then_repair(key: str) -> StoredObject | None:
        found = await real_head(key)
        if key == stored.key and not repaired:
            with pytest.raises(OriginalUnavailable):
                await service.original(api_uow, store, owner, lost)
            repaired.append(await upload_directly(owner, STATEMENT))
        return found

    monkeypatch.setattr(store, "head", head_then_repair)

    await verify(migrator_uow, store, deep=False)

    assert list((await owner_storage.files(owner)).values()) == ["stored"]
    assert {job_id: stage for job_id, _, stage in await owner_storage.jobs(owner)} == {
        lost: "failed",
        repaired[0]: "queued",
    }
    assert len(await owner_storage.objects(owner)) == 1


async def test_verify_marks_a_missing_object_and_fails_the_open_imports(
    client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
    migrator_uow: UnitOfWork,
    original_store: OriginalStore,
) -> None:
    import_id = upload(client, alice).json()["import_id"]
    await original_store.delete(await the_key(owner_storage, owner))

    await verify(migrator_uow, original_store, deep=False)

    assert list((await owner_storage.files(owner)).values()) == ["missing"]
    found = client.get(f"{IMPORTS}/{import_id}", headers=alice).json()
    assert (found["stage"], found["failure_reason"]) == (
        "failed",
        "original_unavailable",
    )


async def test_verify_counts_a_file_still_missing_from_an_earlier_run(
    client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
    migrator_uow: UnitOfWork,
    original_store: OriginalStore,
) -> None:
    """Its report after a restore says what is still missing, not only what went
    missing since the last run."""
    upload(client, alice)
    await original_store.delete(await the_key(owner_storage, owner))
    first = await verify(migrator_uow, original_store, deep=False)

    again = await verify(migrator_uow, original_store, deep=False)

    assert first.missing >= 1
    assert (again.missing, again.restored) == (first.missing, 0)


async def test_the_grace_cutoff_is_in_utc_whatever_the_sessions_time_zone(
    worker_database: WorkerDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """psycopg reads a time in the session's zone, where an hour back can be the
    same instant across a change of clocks."""
    monkeypatch.setenv("PGTZ", "America/New_York")
    database = worker_database.settings_for("portled_migrator")
    engine = create_database_engine(database.model_copy(update={"driver": "psycopg"}))
    try:
        cutoff = await grace_cutoff(UnitOfWork(engine), timedelta(hours=1))
    finally:
        await engine.dispose()

    assert cutoff.utcoffset() == timedelta(0)


async def test_verify_marks_an_object_of_another_size_corrupt(
    client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
    migrator_uow: UnitOfWork,
    original_store: OriginalStore,
) -> None:
    upload(client, alice)
    await put(original_store, await the_key(owner_storage, owner), b"shorter")

    await verify(migrator_uow, original_store, deep=False)

    assert list((await owner_storage.files(owner)).values()) == ["corrupt"]


async def test_only_a_deep_verify_reads_the_bytes(
    client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
    migrator_uow: UnitOfWork,
    original_store: OriginalStore,
) -> None:
    upload(client, alice)
    same_size = STATEMENT.replace(b"20.00", b"99.99")
    await put(original_store, await the_key(owner_storage, owner), same_size)

    await verify(migrator_uow, original_store, deep=False)
    after_a_quick_verify = await owner_storage.files(owner)
    await verify(migrator_uow, original_store, deep=True)

    assert list(after_a_quick_verify.values()) == ["stored"]
    assert list((await owner_storage.files(owner)).values()) == ["corrupt"]


async def test_verify_stores_a_restored_object_again_and_the_import_stays_failed(
    client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
    migrator_uow: UnitOfWork,
    original_store: OriginalStore,
) -> None:
    import_id = upload(client, alice).json()["import_id"]
    key = await the_key(owner_storage, owner)
    await original_store.delete(key)
    await verify(migrator_uow, original_store, deep=False)
    await put(original_store, key, STATEMENT)

    await verify(migrator_uow, original_store, deep=False)

    assert list((await owner_storage.files(owner)).values()) == ["stored"]
    assert client.get(f"{IMPORTS}/{import_id}", headers=alice).json()["stage"] == (
        "failed"
    )


async def test_verify_keeps_a_corrupt_file_corrupt_while_its_bytes_differ(
    client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
    migrator_uow: UnitOfWork,
    original_store: OriginalStore,
) -> None:
    """A corrupt file of the right size goes back to stored only on its SHA-256."""
    upload(client, alice)
    same_size = STATEMENT.replace(b"20.00", b"99.99")
    await put(original_store, await the_key(owner_storage, owner), same_size)
    await verify(migrator_uow, original_store, deep=True)

    await verify(migrator_uow, original_store, deep=False)

    assert list((await owner_storage.files(owner)).values()) == ["corrupt"]


def storage_env(
    worker_database: WorkerDatabase, store: ObjectStoreSettings, role: str
) -> dict[str, str]:
    database = worker_database.settings_for(role)
    return {
        "PORTLED_DATABASE__DRIVER": database.driver,
        "PORTLED_DATABASE__HOST": database.host,
        "PORTLED_DATABASE__PORT": str(database.port),
        "PORTLED_DATABASE__NAME": database.name,
        "PORTLED_DATABASE__USER": database.user,
        "PORTLED_DATABASE__PASSWORD": database.password.get_secret_value(),
        "PORTLED_OBJECT_STORE__ENDPOINT_URL": store.endpoint_url,
        "PORTLED_OBJECT_STORE__REGION": store.region,
        "PORTLED_OBJECT_STORE__BUCKET": store.bucket,
        "PORTLED_OBJECT_STORE__ACCESS_KEY_ID": store.access_key_id,
        "PORTLED_OBJECT_STORE__SECRET_ACCESS_KEY": (
            store.secret_access_key.get_secret_value()
        ),
    }


async def run(env: dict[str, str], *args: str) -> Result:
    """In its own thread, where it starts its own event loop."""
    return await asyncio.to_thread(CliRunner().invoke, app, ["storage", *args], env=env)


async def test_the_sweep_command_prints_its_counts_and_never_a_name(
    worker_database: WorkerDatabase,
    object_store: ObjectStoreSettings,
    failing_client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
) -> None:
    upload(failing_client, alice)
    env = storage_env(worker_database, object_store, "portled_migrator")

    result = await run(env, "sweep", "--older-than", "0s")

    assert result.exit_code == 0, result.output
    assert result.output.startswith("Removed ")
    assert "statement.csv" not in result.output
    assert str(owner) not in result.output
    assert await owner_storage.files(owner) == {}


async def test_the_verify_command_prints_its_counts(
    worker_database: WorkerDatabase,
    object_store: ObjectStoreSettings,
    client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
    original_store: OriginalStore,
) -> None:
    upload(client, alice)
    await original_store.delete(await the_key(owner_storage, owner))
    env = storage_env(worker_database, object_store, "portled_migrator")

    result = await run(env, "verify", "--deep")

    assert result.exit_code == 0, result.output
    assert result.output.startswith("Checked ")
    assert list((await owner_storage.files(owner)).values()) == ["missing"]


@pytest.mark.parametrize("command", ["sweep", "verify"])
async def test_the_storage_commands_refuse_to_run_as_the_api_role(
    worker_database: WorkerDatabase, object_store: ObjectStoreSettings, command: str
) -> None:
    env = storage_env(worker_database, object_store, "portled_api")

    result = await run(env, command)

    assert result.exit_code == 1
    assert "only portled_migrator may run the storage commands" in result.output


async def test_an_older_than_that_is_not_a_duration_is_refused(
    worker_database: WorkerDatabase, object_store: ObjectStoreSettings
) -> None:
    env = storage_env(worker_database, object_store, "portled_migrator")

    result = await run(env, "sweep", "--older-than", "an hour")

    assert result.exit_code == 2

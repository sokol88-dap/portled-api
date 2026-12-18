"""Each storage failure an upload can meet, and its recovery, against the real store
(docs/import-pipeline.md#storage-recovery)."""

import hashlib
import io
from typing import TYPE_CHECKING
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient

from src.common.ids import OwnerId
from src.config import ApiSettings, ObjectStoreSettings
from src.imports import repository
from src.imports.object_store import OriginalStore, s3_client

if TYPE_CHECKING:
    from conftest import IdentityProvider, OpenClient, OwnerStorage

IMPORTS = "/api/v1/imports"
ME = "/api/v1/auth/me"
STATEMENT = b"date,amount\n2026-11-30,20.00\n"
KEY = "upload-1"


def upload(
    client: TestClient,
    headers: dict[str, str],
    content: bytes = STATEMENT,
    key: str | None = None,
) -> httpx2.Response:
    return client.post(
        IMPORTS,
        files={"file": ("statement.csv", content)},
        headers={**headers, **({"Idempotency-Key": key} if key else {})},
    )


def outcome(response: httpx2.Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["reason"]


def owner_of(client: TestClient, headers: dict[str, str]) -> OwnerId:
    return OwnerId(UUID(client.get(ME, headers=headers).json()["id"]))


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def owner(client: TestClient, alice: dict[str, str]) -> OwnerId:
    return owner_of(client, alice)


@pytest.fixture
def commit_fails(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """The transaction after the put fails, once its file is marked stored."""

    async def fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("the connection dropped")

    monkeypatch.setattr(repository, "insert_job", fail)
    return monkeypatch


async def test_a_failed_put_gives_503_and_leaves_a_pending_row_that_a_retry_heals(
    client: TestClient,
    open_client: OpenClient,
    store_down_settings: ApiSettings,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
) -> None:
    failed = upload(open_client(store_down_settings), alice)
    left = await owner_storage.files(owner)

    retried = upload(client, alice)

    assert outcome(failed) == (503, "object_store_unavailable")
    assert list(left.values()) == ["pending"]
    assert retried.status_code == 202
    assert await owner_storage.files(owner) == dict.fromkeys(left, "stored")
    assert len(await owner_storage.jobs(owner)) == 1
    assert len(await owner_storage.objects(owner)) == 1


async def test_a_put_that_failed_after_its_bytes_arrived_is_healed_by_a_retry(
    client: TestClient,
    open_client: OpenClient,
    put_failing_late: OriginalStore,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
) -> None:
    failed = upload(open_client(original_store=put_failing_late), alice)
    left = await owner_storage.files(owner)
    objects_left = await owner_storage.objects(owner)

    retried = upload(client, alice)

    assert outcome(failed) == (503, "object_store_unavailable")
    assert (list(left.values()), len(objects_left)) == (["pending"], 1)
    assert retried.status_code == 202
    assert await owner_storage.files(owner) == dict.fromkeys(left, "stored")
    assert len(await owner_storage.jobs(owner)) == 1
    assert [listed.key for listed in await owner_storage.objects(owner)] == [
        listed.key for listed in objects_left
    ]


async def test_a_failure_after_the_put_leaves_a_pending_row_with_its_object(
    client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
    commit_fails: pytest.MonkeyPatch,
) -> None:
    failed = upload(client, alice)

    assert outcome(failed) == (500, "internal_server_error")
    assert list((await owner_storage.files(owner)).values()) == ["pending"]
    assert len(await owner_storage.objects(owner)) == 1
    assert await owner_storage.jobs(owner) == []


async def test_a_retry_after_a_failure_after_the_put_stores_the_file_with_a_job(
    client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
    commit_fails: pytest.MonkeyPatch,
) -> None:
    upload(client, alice)
    left = await owner_storage.files(owner)
    commit_fails.undo()

    retried = upload(client, alice)

    assert retried.status_code == 202
    assert await owner_storage.files(owner) == dict.fromkeys(left, "stored")
    [(import_id, file_id, stage)] = await owner_storage.jobs(owner)
    assert (str(import_id), file_id, stage) == (
        retried.json()["import_id"],
        *left,
        "queued",
    )


async def test_a_lost_response_is_replayed_with_the_same_key_without_a_second_job(
    client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
) -> None:
    lost = upload(client, alice, key=KEY)

    retried = upload(client, alice, key=KEY)

    assert (retried.status_code, retried.json()) == (202, lost.json())
    assert retried.headers["Idempotent-Replayed"] == "true"
    assert retried.headers["Location"] == lost.headers["Location"]
    assert "Idempotent-Replayed" not in lost.headers
    assert len(await owner_storage.jobs(owner)) == 1


async def test_a_commit_that_failed_with_a_key_makes_its_job_on_retry(
    client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
    commit_fails: pytest.MonkeyPatch,
) -> None:
    failed = upload(client, alice, key=KEY)
    commit_fails.undo()

    retried = upload(client, alice, key=KEY)
    replayed = upload(client, alice, key=KEY)

    assert failed.status_code == 500
    assert retried.status_code == 202
    assert "Idempotent-Replayed" not in retried.headers
    assert replayed.json() == retried.json()
    assert len(await owner_storage.jobs(owner)) == 1


async def test_the_same_key_with_another_file_gets_409(
    client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
) -> None:
    upload(client, alice, key=KEY)

    response = upload(client, alice, b"other bytes", key=KEY)

    assert outcome(response) == (409, "idempotency_key_reused")
    assert len(await owner_storage.jobs(owner)) == 1


def test_the_same_key_with_another_account_or_language_gets_409(
    client: TestClient, alice: dict[str, str]
) -> None:
    upload(client, alice, key=KEY)

    response = client.post(
        IMPORTS,
        files={"file": ("statement.csv", STATEMENT)},
        data={"language": "en"},
        headers={**alice, "Idempotency-Key": KEY},
    )

    assert outcome(response) == (409, "idempotency_key_reused")


async def test_a_replayed_keyed_upload_still_stores_its_missing_file_again(
    client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
) -> None:
    """The retry puts the bytes back, then replays the first answer."""
    first = upload(client, alice, key=KEY)
    import_id = first.json()["import_id"]
    [stored] = await owner_storage.objects(owner)
    await owner_storage.store.delete(stored.key)
    client.get(f"{IMPORTS}/{import_id}/file", headers=alice)

    retried = upload(client, alice, key=KEY)

    assert (retried.status_code, retried.headers["Idempotent-Replayed"]) == (
        202,
        "true",
    )
    assert list((await owner_storage.files(owner)).values()) == ["stored"]
    downloaded = client.get(f"{IMPORTS}/{import_id}/file", headers=alice)
    assert (downloaded.status_code, downloaded.content) == (200, STATEMENT)
    assert len(await owner_storage.jobs(owner)) == 1


async def test_a_reupload_puts_back_an_object_lost_while_its_file_says_stored(
    client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
) -> None:
    """Nothing has noticed the loss yet: no download, no verify."""
    upload(client, alice)
    [stored] = await owner_storage.objects(owner)
    await owner_storage.store.delete(stored.key)

    again = upload(client, alice).json()["import_id"]

    assert len(await owner_storage.objects(owner)) == 1
    downloaded = client.get(f"{IMPORTS}/{again}/file", headers=alice)
    assert (downloaded.status_code, downloaded.content) == (200, STATEMENT)


@pytest.mark.parametrize("checksum", [True, False], ids=["own-checksum", "none"])
async def test_a_reupload_puts_back_other_bytes_of_the_same_size(
    client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
    object_store: ObjectStoreSettings,
    checksum: bool,
) -> None:
    """As a bad restore leaves it: the size is right, the SHA-256 the store keeps
    is the other bytes', or there is none."""
    upload(client, alice)
    [stored] = await owner_storage.objects(owner)
    other = bytes(byte ^ 1 for byte in STATEMENT)
    if checksum:
        await owner_storage.store.put(
            stored.key, io.BytesIO(other), len(other), hashlib.sha256(other).digest()
        )
    else:
        s3_client(object_store).put_object(
            Bucket=object_store.bucket, Key=stored.key, Body=other
        )

    again = upload(client, alice).json()["import_id"]

    downloaded = client.get(f"{IMPORTS}/{again}/file", headers=alice)
    assert (downloaded.status_code, downloaded.content) == (200, STATEMENT)


async def test_an_upload_of_the_same_bytes_stores_a_missing_file_again(
    client: TestClient,
    alice: dict[str, str],
    owner: OwnerId,
    owner_storage: OwnerStorage,
) -> None:
    lost = upload(client, alice).json()["import_id"]
    [stored] = await owner_storage.objects(owner)
    await owner_storage.store.delete(stored.key)
    client.get(f"{IMPORTS}/{lost}/file", headers=alice)

    again = upload(client, alice).json()["import_id"]

    assert list((await owner_storage.files(owner)).values()) == ["stored"]
    downloaded = client.get(f"{IMPORTS}/{again}/file", headers=alice)
    assert (downloaded.status_code, downloaded.content) == (200, STATEMENT)
    assert client.get(f"{IMPORTS}/{lost}", headers=alice).json()["stage"] == "failed"

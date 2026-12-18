"""``GET /imports/{id}/file``: the owner's original, streamed through the API
(docs/security.md#file-privacy)."""

import hashlib
import io
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient

from src.common.errors import ObjectStoreUnavailable
from src.common.ids import OwnerId
from src.config import ApiSettings, ObjectStoreSettings
from src.imports.object_store import CHUNK_BYTES, OriginalStore, S3OriginalStore

if TYPE_CHECKING:
    from conftest import IdentityProvider, OpenClient, OwnerStorage

IMPORTS = "/api/v1/imports"
ME = "/api/v1/auth/me"
STATEMENT = b"date,amount\n2026-11-30,20.00\n"
# Longer than one and than two of the chunks the store is read in.
MEDIUM = b"".join(b"%08d,20.00\n" % line for line in range(3 * CHUNK_BYTES // 30))
LARGE = b"".join(b"%08d,20.00\n" % line for line in range(3 * CHUNK_BYTES // 15))


def uploaded(
    client: TestClient, headers: dict[str, str], content: bytes = STATEMENT
) -> str:
    response = client.post(
        IMPORTS, files={"file": ("statement.csv", content)}, headers=headers
    )
    assert response.status_code == 202, response.text
    import_id: str = response.json()["import_id"]
    return import_id


def owner_of(client: TestClient, headers: dict[str, str]) -> OwnerId:
    return OwnerId(UUID(client.get(ME, headers=headers).json()["id"]))


def reason(response: httpx2.Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["reason"]


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def boris(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("boris")


def test_the_original_downloads_with_the_private_file_headers(
    client: TestClient, alice: dict[str, str]
) -> None:
    import_id = uploaded(client, alice)

    response = client.get(f"{IMPORTS}/{import_id}/file", headers=alice)

    assert (response.status_code, response.content) == (200, STATEMENT)
    assert {
        name: response.headers[name]
        for name in (
            "Content-Type",
            "Content-Disposition",
            "Content-Length",
            "X-Content-Type-Options",
            "Cache-Control",
        )
    } == {
        "Content-Type": "application/octet-stream",
        "Content-Disposition": "attachment",
        "Content-Length": str(len(STATEMENT)),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
    }


def test_a_download_without_a_token_gets_401(
    client: TestClient, alice: dict[str, str]
) -> None:
    import_id = uploaded(client, alice)

    response = client.get(f"{IMPORTS}/{import_id}/file")

    assert reason(response) == (401, "not_authenticated")


def test_boris_gets_404_for_alices_original_before_any_storage_call(
    client: TestClient,
    open_client: OpenClient,
    store_down_settings: ApiSettings,
    alice: dict[str, str],
    boris: dict[str, str],
) -> None:
    """With the store down, any call to it would give 503."""
    import_id = uploaded(client, alice)

    response = open_client(store_down_settings).get(
        f"{IMPORTS}/{import_id}/file", headers=boris
    )

    assert reason(response) == (404, "not_found")


async def test_a_deleted_object_gives_409_marks_the_file_missing_and_fails_its_jobs(
    client: TestClient, alice: dict[str, str], owner_storage: OwnerStorage
) -> None:
    import_id = uploaded(client, alice)
    owner = owner_of(client, alice)
    [stored] = await owner_storage.objects(owner)
    await owner_storage.store.delete(stored.key)

    response = client.get(f"{IMPORTS}/{import_id}/file", headers=alice)

    assert reason(response) == (409, "original_unavailable")
    assert list((await owner_storage.files(owner)).values()) == ["missing"]
    found = client.get(f"{IMPORTS}/{import_id}", headers=alice).json()
    assert (found["stage"], found["failure_reason"]) == (
        "failed",
        "original_unavailable",
    )
    assert found["failure_detail"]


async def test_a_missing_file_gets_409_without_asking_the_store_again(
    client: TestClient,
    open_client: OpenClient,
    store_down_settings: ApiSettings,
    alice: dict[str, str],
    owner_storage: OwnerStorage,
) -> None:
    """With the store down, a call to it would give 503."""
    import_id = uploaded(client, alice)
    [stored] = await owner_storage.objects(owner_of(client, alice))
    await owner_storage.store.delete(stored.key)
    original = f"{IMPORTS}/{import_id}/file"
    client.get(original, headers=alice)

    response = open_client(store_down_settings).get(original, headers=alice)

    assert reason(response) == (409, "original_unavailable")


async def test_an_object_of_another_length_gives_409_and_marks_the_file_corrupt(
    client: TestClient, alice: dict[str, str], owner_storage: OwnerStorage
) -> None:
    """As after a restore that put other bytes at the key: the response would
    otherwise start with a length the stream can't keep."""
    import_id = uploaded(client, alice)
    owner = owner_of(client, alice)
    [stored] = await owner_storage.objects(owner)
    other = b"shorter"
    await owner_storage.store.put(
        stored.key, io.BytesIO(other), len(other), hashlib.sha256(other).digest()
    )

    response = client.get(f"{IMPORTS}/{import_id}/file", headers=alice)

    assert reason(response) == (409, "original_unavailable")
    assert list((await owner_storage.files(owner)).values()) == ["corrupt"]


async def substitute(
    owner_storage: OwnerStorage, owner: OwnerId, content: bytes
) -> None:
    """Put other bytes of the same length at the file's key, as a bad restore can."""
    [stored] = await owner_storage.objects(owner)
    other = bytes(byte ^ 1 for byte in content)
    await owner_storage.store.put(
        stored.key, io.BytesIO(other), len(other), hashlib.sha256(other).digest()
    )


@pytest.mark.parametrize("content", [MEDIUM, LARGE], ids=["medium", "large"])
def test_a_large_original_downloads_whole(
    client: TestClient, alice: dict[str, str], content: bytes
) -> None:
    import_id = uploaded(client, alice, content)

    response = client.get(f"{IMPORTS}/{import_id}/file", headers=alice)

    assert response.status_code == 200
    assert response.content == content


async def test_a_substitute_of_the_same_length_gives_409_and_marks_the_file_corrupt(
    client: TestClient, alice: dict[str, str], owner_storage: OwnerStorage
) -> None:
    import_id = uploaded(client, alice)
    owner = owner_of(client, alice)
    await substitute(owner_storage, owner, STATEMENT)

    response = client.get(f"{IMPORTS}/{import_id}/file", headers=alice)

    assert reason(response) == (409, "original_unavailable")
    assert list((await owner_storage.files(owner)).values()) == ["corrupt"]


@pytest.mark.parametrize("content", [MEDIUM, LARGE], ids=["medium", "large"])
async def test_a_longer_substitute_gets_409_before_any_byte_is_sent(
    client: TestClient,
    alice: dict[str, str],
    owner_storage: OwnerStorage,
    content: bytes,
) -> None:
    """The whole object is checked before the response starts, so no byte of a
    wrong one ever reaches the client."""
    import_id = uploaded(client, alice, content)
    owner = owner_of(client, alice)
    await substitute(owner_storage, owner, content)

    response = client.get(f"{IMPORTS}/{import_id}/file", headers=alice)

    assert reason(response) == (409, "original_unavailable")
    assert list((await owner_storage.files(owner)).values()) == ["corrupt"]


class FailsOnFirstRead:
    """An object the store opened, then failed to send."""

    def __init__(self, size: int) -> None:
        self.size = size

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._chunks()

    async def _chunks(self) -> AsyncIterator[bytes]:
        raise ObjectStoreUnavailable()
        yield b""

    async def aclose(self) -> None:
        pass


def test_a_store_that_fails_on_the_first_read_gives_503(
    client: TestClient,
    open_client: OpenClient,
    object_store: ObjectStoreSettings,
    alice: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before the response starts, so the client gets the error, not a short 200."""
    import_id = uploaded(client, alice)
    store: OriginalStore = S3OriginalStore(object_store)

    async def opened(_key: str) -> FailsOnFirstRead:
        return FailsOnFirstRead(len(STATEMENT))

    monkeypatch.setattr(store, "open", opened)

    response = open_client(original_store=store).get(
        f"{IMPORTS}/{import_id}/file", headers=alice
    )

    assert reason(response) == (503, "object_store_unavailable")

"""What the API needs of the pinned store, proven before anything is built on it
(docs/operations.md#object-storage): presigned GETs with path-style addressing that
expire and name one object, and puts that carry their SHA-256."""

import hashlib
import io
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import botocore.auth
import httpx2
import pytest

from src.common.errors import ObjectStoreUnavailable
from src.common.ids import new_id
from src.config import ObjectStoreSettings
from src.imports.object_store import (
    OriginalStore,
    S3OriginalStore,
    StoredObject,
    s3_client,
)

STATEMENT = b"date,amount\n2026-11-30,20.00\n"


@pytest.fixture(autouse=True)
def quiet_http_client(caplog: pytest.LogCaptureFixture) -> None:
    """A presigned URL is a credential. httpx2, the test's own client, logs each
    URL at INFO, and botocore.auth the signature it computes at DEBUG, which the
    API's ``log_as_json`` quiets (``test_logging_redaction.py``)."""
    caplog.set_level(logging.WARNING, logger="httpx2")
    caplog.set_level(logging.WARNING, logger="botocore.auth")


@pytest.fixture
def two_objects(
    object_store: ObjectStoreSettings,
) -> Iterator[tuple[str, str]]:
    client = s3_client(object_store)
    keys = (f"capabilities/{new_id()}", f"capabilities/{new_id()}")
    for key in keys:
        client.put_object(Bucket=object_store.bucket, Key=key, Body=STATEMENT)
    yield keys
    for key in keys:
        client.delete_object(Bucket=object_store.bucket, Key=key)


def presigned_get(settings: ObjectStoreSettings, key: str, expires_in: int) -> str:
    return s3_client(settings).generate_presigned_url(
        "get_object",
        Params={"Bucket": settings.bucket, "Key": key},
        ExpiresIn=expires_in,
    )


def test_a_presigned_get_reads_the_object_with_path_style_addressing(
    object_store: ObjectStoreSettings, two_objects: tuple[str, str]
) -> None:
    url = presigned_get(object_store, two_objects[0], expires_in=60)

    response = httpx2.get(url)

    # Only the path: an assertion's report must never show the signed query.
    path = urlsplit(url).path
    assert path == f"/{object_store.bucket}/{two_objects[0]}"
    assert (response.status_code, response.content) == (200, STATEMENT)


def test_a_presigned_get_is_refused_for_another_key(
    object_store: ObjectStoreSettings, two_objects: tuple[str, str]
) -> None:
    first, other = two_objects
    url = presigned_get(object_store, first, expires_in=60)

    response = httpx2.get(url.replace(first, other))

    assert response.status_code == 403
    assert response.content != STATEMENT


def test_a_presigned_get_is_refused_once_it_expires(
    object_store: ObjectStoreSettings,
    two_objects: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Signed an hour ago for a minute, so the store's clock decides without a wait.
    Garage answers an expired URL with 400 InvalidRequest where S3 answers 403."""
    an_hour_ago = datetime.now(UTC) - timedelta(hours=1)
    monkeypatch.setattr(botocore.auth, "get_current_datetime", lambda: an_hour_ago)
    url = presigned_get(object_store, two_objects[0], expires_in=60)
    monkeypatch.undo()

    response = httpx2.get(url)

    assert response.status_code in {400, 403}
    assert response.content != STATEMENT


async def test_a_put_whose_sha256_differs_is_refused_and_leaves_no_object(
    original_store: OriginalStore,
) -> None:
    key = f"capabilities/{new_id()}"
    wrong = hashlib.sha256(b"other bytes").digest()

    with pytest.raises(ObjectStoreUnavailable):
        await original_store.put(key, io.BytesIO(STATEMENT), len(STATEMENT), wrong)

    assert await original_store.head(key) is None


async def test_a_put_with_its_sha256_stores_the_bytes(
    original_store: OriginalStore,
) -> None:
    key = f"capabilities/{new_id()}"
    digest = hashlib.sha256(STATEMENT).digest()

    await original_store.put(key, io.BytesIO(STATEMENT), len(STATEMENT), digest)

    chunks = await original_store.open(key)
    assert chunks is not None
    assert b"".join([chunk async for chunk in chunks]) == STATEMENT
    assert await original_store.head(key) == StoredObject(len(STATEMENT), digest)
    await original_store.delete(key)
    assert await original_store.open(key) is None


@pytest.fixture
def no_bucket(object_store: ObjectStoreSettings) -> OriginalStore:
    return S3OriginalStore(
        object_store.model_copy(update={"bucket": f"no-such-{new_id()}"})
    )


async def test_a_missing_bucket_is_no_answer_about_an_object(
    no_bucket: OriginalStore,
) -> None:
    """A HEAD answers a missing bucket with the same bare 404 as a missing key."""
    with pytest.raises(ObjectStoreUnavailable):
        await no_bucket.head(f"capabilities/{new_id()}")
    with pytest.raises(ObjectStoreUnavailable):
        await no_bucket.open(f"capabilities/{new_id()}")


def test_no_log_shows_a_presigned_url(
    object_store: ObjectStoreSettings,
    two_objects: tuple[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    url = presigned_get(object_store, two_objects[0], expires_in=60)
    [signature] = parse_qs(urlsplit(url).query)["X-Amz-Signature"]

    httpx2.get(url)

    assert any(record.levelno == logging.DEBUG for record in caplog.records)
    # Booleans only: a failing assert shows what it compares.
    assert [part in caplog.text for part in (url, signature)] == [False, False]


async def test_head_names_the_sha256_the_store_keeps_for_the_object(
    original_store: OriginalStore, object_store: ObjectStoreSettings
) -> None:
    """Only a put that sent one: the store keeps no SHA-256 for other objects."""
    with_checksum, without = f"capabilities/{new_id()}", f"capabilities/{new_id()}"
    digest = hashlib.sha256(STATEMENT).digest()
    await original_store.put(
        with_checksum, io.BytesIO(STATEMENT), len(STATEMENT), digest
    )
    s3_client(object_store).put_object(
        Bucket=object_store.bucket, Key=without, Body=STATEMENT
    )

    heads = [await original_store.head(key) for key in (with_checksum, without)]

    assert heads == [
        StoredObject(len(STATEMENT), digest),
        StoredObject(len(STATEMENT), None),
    ]
    for key in (with_checksum, without):
        await original_store.delete(key)


def test_presign_get_signs_a_get_of_one_object_for_its_lifetime(
    object_store: ObjectStoreSettings, two_objects: tuple[str, str]
) -> None:
    store = S3OriginalStore(object_store)

    signed = store.presign_get(two_objects[0], timedelta(seconds=90))

    query = parse_qs(urlsplit(signed.url).query)
    signed_at = datetime.strptime(query["X-Amz-Date"][0], "%Y%m%dT%H%M%S%z")
    assert query["X-Amz-Expires"] == ["90"]
    assert signed.expires_at == signed_at + timedelta(seconds=90)
    assert httpx2.get(signed.url).content == STATEMENT

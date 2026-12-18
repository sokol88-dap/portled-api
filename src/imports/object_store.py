"""Originals in the private bucket (docs/import-pipeline.md#intake-and-object-storage).

The only module that imports the S3 library (docs/architecture.md#layering-and-the-
purity-rule). boto3 blocks, so each call runs in a worker thread, from a limiter of
the store's own: a slow store can't take the threads other requests need.
"""

import base64
import logging
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, BinaryIO, Protocol
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import anyio.to_thread
import boto3
from anyio import CapacityLimiter
from anyio.lowlevel import RunVar
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from src.common.errors import ObjectStoreUnavailable
from src.common.ids import OwnerId
from src.config import ObjectStoreSettings

if TYPE_CHECKING:
    from botocore.response import StreamingBody
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_s3.type_defs import (
        ListObjectsV2OutputTypeDef,
        PutObjectOutputTypeDef,
    )

logger = logging.getLogger(__name__)

CHUNK_BYTES = 64 * 1024
# As many threads as the client keeps connections: more would open and drop extras.
STORE_THREADS = 10
# Signature version 4 with path-style addressing, which any S3-compatible store
# takes. A store that doesn't answer fails a request within seconds, not minutes.
_CLIENT_CONFIG = Config(
    signature_version="s3v4",
    s3={"addressing_style": "path"},
    connect_timeout=5,
    read_timeout=30,
    # Two attempts in all, the first included.
    retries={"mode": "standard", "total_max_attempts": 2},
    max_pool_connections=STORE_THREADS,
)
_SIGV4_DATE = "%Y%m%dT%H%M%SZ"
# One limiter per event loop, as anyio keeps its default one.
_STORE_THREADS: RunVar[CapacityLimiter] = RunVar("object_store_threads")
# HEAD answers a missing object with a bare 404, GET with NoSuchKey.
_NO_SUCH_OBJECT = frozenset({"404", "NoSuchKey", "NotFound"})
ORIGINALS_ROOT = "owners/"
# A UUID as str() writes one, so a key written some other way has no owner.
_UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_OWNERS_ORIGINALS = re.compile(f"{ORIGINALS_ROOT}({_UUID})/originals/")


def originals_prefix(owner_id: OwnerId) -> str:
    return f"{ORIGINALS_ROOT}{owner_id}/originals/"


def owner_of(key: str) -> OwnerId | None:
    """The owner under whose originals ``key`` lies, as ``original_key`` writes it."""
    found = _OWNERS_ORIGINALS.match(key)
    return None if found is None else OwnerId(UUID(found[1]))


def original_key(owner_id: OwnerId, file_id: UUID) -> str:
    """Built from server-generated IDs only, never from the client's filename."""
    return f"{originals_prefix(owner_id)}{file_id}"


@dataclass(frozen=True, slots=True)
class ListedObject:
    key: str
    last_modified: datetime


@dataclass(frozen=True, slots=True)
class PresignedUrl:
    """A URL that reads one object until ``expires_at``, the signature's own date
    plus its life, as the store judges it. Whoever holds the URL can read the
    object: never store or log it."""

    url: str = field(repr=False)
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class StoredObject:
    """An object's size, and the SHA-256 the store keeps for it: only an object put
    with one has it."""

    size: int
    sha256: bytes | None


class OpenedObject:
    """An object's bytes as the store sends them, and their length as it states it.
    Read them to the end, or close it."""

    def __init__(self, body: StreamingBody, size: int) -> None:
        self.size = size
        self._body = body

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._chunks()

    async def aclose(self) -> None:
        await _in_store_thread(self._body.close)

    async def _chunks(self) -> AsyncIterator[bytes]:
        try:
            while chunk := await _call("read", partial(self._body.read, CHUNK_BYTES)):
                yield chunk
        finally:
            self._body.close()


class OriginalStore(Protocol):
    async def put(self, key: str, file: BinaryIO, size: int, sha256: bytes) -> None:
        """Write the file's bytes, from its start, as the object. The store refuses
        bytes whose SHA-256 differs."""
        ...

    async def open(self, key: str) -> OpenedObject | None:
        """The object's bytes in chunks, or ``None`` if there is no such object."""
        ...

    async def head(self, key: str) -> StoredObject | None:
        """The object's size and SHA-256, or ``None`` if there is no such object."""
        ...

    async def delete(self, key: str) -> None: ...

    def keys(self, prefix: str) -> AsyncIterator[ListedObject]:
        """Every object under ``prefix``, a page at a time."""
        ...

    def presign_get(self, key: str, expires_in: timedelta) -> PresignedUrl:
        """A URL that reads the object for ``expires_in`` of whole seconds from its
        signature's date, signed without a call to the store."""
        ...


def s3_client(
    settings: ObjectStoreSettings, endpoint_url: str | None = None
) -> S3Client:
    client: S3Client = boto3.client(
        "s3",
        endpoint_url=endpoint_url or settings.endpoint_url,
        region_name=settings.region,
        aws_access_key_id=settings.access_key_id,
        aws_secret_access_key=settings.secret_access_key.get_secret_value(),
        config=_CLIENT_CONFIG,
    )
    return client


class S3OriginalStore:
    """Any error but a missing object is ``ObjectStoreUnavailable``. Only a lookup,
    ``open`` or ``head``, takes a 404 to mean that the object is missing."""

    def __init__(self, settings: ObjectStoreSettings) -> None:
        self._bucket = settings.bucket
        self._client = s3_client(settings)
        self._presigner = s3_client(settings, settings.presign_endpoint)

    async def put(self, key: str, file: BinaryIO, size: int, sha256: bytes) -> None:
        def put_from_the_start() -> PutObjectOutputTypeDef:
            # An earlier put of the same file has read it to its end.
            file.seek(0)
            return self._client.put_object(
                Bucket=self._bucket,
                Key=key,
                Body=file,
                ContentLength=size,
                ChecksumSHA256=base64.b64encode(sha256).decode("ascii"),
            )

        await _call("put", put_from_the_start)

    async def open(self, key: str) -> OpenedObject | None:
        found = await _find(
            "get", partial(self._client.get_object, Bucket=self._bucket, Key=key)
        )
        if found is None:
            await self._require_bucket()
            return None
        return OpenedObject(found["Body"], found["ContentLength"])

    async def head(self, key: str) -> StoredObject | None:
        found = await _find(
            "head",
            partial(
                self._client.head_object,
                Bucket=self._bucket,
                Key=key,
                ChecksumMode="ENABLED",
            ),
        )
        if found is None:
            await self._require_bucket()
            return None
        # Absent for an object put without one, whatever the stubs say.
        checksum = found.get("ChecksumSHA256", "")
        return StoredObject(
            found["ContentLength"], base64.b64decode(checksum) if checksum else None
        )

    async def delete(self, key: str) -> None:
        await _call(
            "delete",
            partial(self._client.delete_object, Bucket=self._bucket, Key=key),
        )

    async def keys(self, prefix: str) -> AsyncIterator[ListedObject]:
        token: str | None = None
        while True:
            page = await _call("list", partial(self._list_page, prefix, token))
            for listed in page.get("Contents", []):
                key, last_modified = listed.get("Key"), listed.get("LastModified")
                if key is not None and last_modified is not None:
                    yield ListedObject(key, last_modified)
            if not page.get("IsTruncated"):
                return
            token = page["NextContinuationToken"]

    def presign_get(self, key: str, expires_in: timedelta) -> PresignedUrl:
        url = self._presigner.generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket, "Key": key},
            ExpiresIn=int(expires_in.total_seconds()),
        )
        # SigV4 dates the signature in the query, to the second.
        [signed] = parse_qs(urlsplit(url).query)["X-Amz-Date"]
        signed_at = datetime.strptime(signed, _SIGV4_DATE).replace(tzinfo=UTC)
        return PresignedUrl(url, signed_at + expires_in)

    async def _require_bucket(self) -> None:
        """A missing bucket can get the same bare 404 as a missing object: it is
        never an answer about the object."""
        found = await _find(
            "head bucket", partial(self._client.head_bucket, Bucket=self._bucket)
        )
        if found is None:
            raise _unavailable("head bucket", "NoSuchBucket")

    def _list_page(self, prefix: str, token: str | None) -> ListObjectsV2OutputTypeDef:
        if token is None:
            return self._client.list_objects_v2(Bucket=self._bucket, Prefix=prefix)
        return self._client.list_objects_v2(
            Bucket=self._bucket, Prefix=prefix, ContinuationToken=token
        )


def store_threads() -> CapacityLimiter:
    """The running event loop's limiter of store calls, made on its first use."""
    try:
        return _STORE_THREADS.get()
    except LookupError:
        limiter = CapacityLimiter(STORE_THREADS)
        _STORE_THREADS.set(limiter)
        return limiter


async def _in_store_thread[T](call: Callable[[], T]) -> T:
    return await anyio.to_thread.run_sync(call, limiter=store_threads())


async def _call[T](operation: str, call: Callable[[], T]) -> T:
    """Every error, a 404 included, means the store can't do it now."""
    try:
        return await _in_store_thread(call)
    except ClientError as error:
        raise _unavailable(operation, _code(error)) from None
    except BotoCoreError as error:
        raise _unavailable(operation, type(error).__name__) from None


async def _find[T](operation: str, call: Callable[[], T]) -> T | None:
    """A lookup: ``None`` when the store answers that there is no such thing."""
    try:
        return await _in_store_thread(call)
    except ClientError as error:
        if _code(error) in _NO_SUCH_OBJECT:
            return None
        raise _unavailable(operation, _code(error)) from None
    except BotoCoreError as error:
        raise _unavailable(operation, type(error).__name__) from None


def _code(error: ClientError) -> str:
    return error.response.get("Error", {}).get("Code", "")


def _unavailable(operation: str, error: str) -> ObjectStoreUnavailable:
    """Logs the operation and the store's error code, never the key or a message."""
    logger.warning(
        "object_store.unavailable", extra={"operation": operation, "error": error}
    )
    return ObjectStoreUnavailable()

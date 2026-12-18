"""Spooling an upload while its multipart body streams in."""

import hashlib
import tempfile
from collections.abc import AsyncIterator, Iterable
from typing import BinaryIO

import pytest
from starlette.exceptions import HTTPException

from src.api.errors import ApiError
from src.imports import uploads
from src.imports.uploads import FORM_OVERHEAD_BYTES, spooled_form

BOUNDARY = "portled-boundary"
CONTENT_TYPE = f"multipart/form-data; boundary={BOUNDARY}"
STATEMENT = b"date,amount\n2026-11-30,20.00\n"


def field(name: str, value: str) -> bytes:
    return (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
        f"{value}\r\n"
    ).encode()


def file_part(
    content: bytes,
    name: str = "file",
    filename: str = "statement.csv",
    content_type: str | None = "text/csv",
) -> bytes:
    headers = f'Content-Disposition: form-data; name="{name}"; filename="{filename}"'
    if content_type is not None:
        headers += f"\r\nContent-Type: {content_type}"
    return f"--{BOUNDARY}\r\n{headers}\r\n\r\n".encode() + content + b"\r\n"


def body(*parts: bytes) -> bytes:
    return b"".join(parts) + f"--{BOUNDARY}--\r\n".encode()


class Stream:
    """A request body sent in chunks, which counts the chunks it handed out."""

    def __init__(self, chunks: Iterable[bytes]) -> None:
        self._chunks = list(chunks)
        self.sent = 0

    @property
    def exhausted(self) -> bool:
        return self.sent == len(self._chunks)

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.sent += 1
            yield chunk


def in_chunks(content: bytes, size: int) -> Stream:
    return Stream(content[i : i + size] for i in range(0, len(content), size))


def read(file: BinaryIO) -> bytes:
    file.seek(0)
    return file.read()


async def test_the_file_is_spooled_with_its_size_sha256_and_metadata() -> None:
    stream = in_chunks(body(file_part(STATEMENT), field("language", "en")), 1024)

    async with spooled_form(CONTENT_TYPE, stream, 1024) as form:
        assert form.file is not None
        assert read(form.file.file) == STATEMENT
        assert (form.file.size, form.file.sha256) == (
            len(STATEMENT),
            hashlib.sha256(STATEMENT).digest(),
        )
        assert (form.file.filename, form.file.content_type) == (
            "statement.csv",
            "text/csv",
        )
        assert form.fields == {"language": "en"}


async def test_a_body_that_arrives_a_byte_at_a_time_is_read_the_same() -> None:
    content = body(field("account_id", "x"), file_part(STATEMENT), field("x", "y"))

    async with spooled_form(CONTENT_TYPE, in_chunks(content, 1), 1024) as form:
        assert form.file is not None
        assert read(form.file.file) == STATEMENT
        assert form.fields == {"account_id": "x", "x": "y"}


async def test_a_file_without_a_content_type_is_declared_octet_stream() -> None:
    content = body(file_part(STATEMENT, content_type=None))

    async with spooled_form(CONTENT_TYPE, in_chunks(content, 64), 1024) as form:
        assert form.file is not None
        assert form.file.content_type == "application/octet-stream"


async def test_a_file_of_exactly_the_limit_is_accepted() -> None:
    content = body(file_part(STATEMENT))

    async with spooled_form(
        CONTENT_TYPE, in_chunks(content, 64), len(STATEMENT)
    ) as form:
        assert form.file is not None
        assert form.file.size == len(STATEMENT)


async def test_a_file_over_the_limit_is_refused_before_the_rest_arrives() -> None:
    stream = in_chunks(body(file_part(b"x" * 4096)), 64)

    with pytest.raises(ApiError) as refusal:
        async with spooled_form(CONTENT_TYPE, stream, 1024):
            pass

    assert (refusal.value.status, refusal.value.reason) == (413, "file_too_large")
    assert not stream.exhausted


async def test_fields_too_large_to_hold_are_refused_too() -> None:
    stream = in_chunks(body(field("language", "x" * (2 * FORM_OVERHEAD_BYTES))), 1024)

    with pytest.raises(ApiError) as refusal:
        async with spooled_form(CONTENT_TYPE, stream, 1024):
            pass

    assert refusal.value.status == 413
    assert not stream.exhausted


async def test_fields_are_held_in_memory_only_up_to_the_overhead() -> None:
    """A field's value is kept in memory, so the file's limit must not bound it."""
    stream = in_chunks(body(field("language", "x" * (2 * FORM_OVERHEAD_BYTES))), 1024)

    with pytest.raises(ApiError) as refusal:
        async with spooled_form(CONTENT_TYPE, stream, 100 * FORM_OVERHEAD_BYTES):
            pass

    assert refusal.value.status == 413
    assert not stream.exhausted


async def test_many_small_parts_are_refused_once_they_pass_the_overhead() -> None:
    """Their names, headers and boundaries count, as well as their values."""
    parts = [field(f"field-{n}", "") for n in range(FORM_OVERHEAD_BYTES // 50)]
    stream = in_chunks(body(*parts), 1024)

    with pytest.raises(ApiError) as refusal:
        async with spooled_form(CONTENT_TYPE, stream, 100 * FORM_OVERHEAD_BYTES):
            pass

    assert refusal.value.status == 413
    assert not stream.exhausted


async def test_a_discarded_file_counts_as_overhead() -> None:
    content = body(file_part(b"x" * (2 * FORM_OVERHEAD_BYTES), name="owner_id"))
    stream = in_chunks(content, 1024)

    with pytest.raises(ApiError) as refusal:
        async with spooled_form(CONTENT_TYPE, stream, 100 * FORM_OVERHEAD_BYTES):
            pass

    assert refusal.value.status == 413
    assert not stream.exhausted


async def test_only_the_part_named_file_is_spooled() -> None:
    """Any other part is a field to refuse, whose bytes are never kept."""
    content = body(file_part(b"other bytes", name="owner_id"), file_part(STATEMENT))

    async with spooled_form(CONTENT_TYPE, in_chunks(content, 64), 1024) as form:
        assert form.file is not None
        assert read(form.file.file) == STATEMENT
        assert form.fields == {"owner_id": ""}


async def test_a_file_part_without_a_filename_is_the_file() -> None:
    """RFC 7578 lets a file part leave out its filename."""
    content = body(
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"\r\n\r\n'.encode()
        + STATEMENT
        + b"\r\n"
    )

    async with spooled_form(CONTENT_TYPE, in_chunks(content, 64), 1024) as form:
        assert form.file is not None
        assert read(form.file.file) == STATEMENT
        assert (form.file.filename, form.file.content_type) == (
            "",
            "application/octet-stream",
        )
        assert form.fields == {}


async def test_a_second_file_part_is_a_field_to_refuse() -> None:
    content = body(file_part(STATEMENT), file_part(b"second"))

    async with spooled_form(CONTENT_TYPE, in_chunks(content, 64), 1024) as form:
        assert form.file is not None
        assert read(form.file.file) == STATEMENT
        assert form.fields == {"file": ""}


async def test_a_body_that_is_not_multipart_has_no_file() -> None:
    stream = in_chunks(b'{"file": "x"}', 64)

    async with spooled_form("application/json", stream, 1024) as form:
        assert (form.file, form.fields) == (None, {})


async def test_a_multipart_body_without_a_boundary_is_a_bad_request() -> None:
    stream = in_chunks(body(file_part(STATEMENT)), 64)

    with pytest.raises(HTTPException) as refusal:
        async with spooled_form("multipart/form-data", stream, 1024):
            pass

    assert refusal.value.status_code == 400


async def test_a_malformed_body_is_a_bad_request() -> None:
    stream = in_chunks(b"--not-the-boundary\r\nnonsense", 64)

    with pytest.raises(HTTPException) as refusal:
        async with spooled_form(CONTENT_TYPE, stream, 1024):
            pass

    assert refusal.value.status_code == 400


async def test_a_body_that_ends_inside_a_part_is_a_bad_request() -> None:
    stream = in_chunks(file_part(STATEMENT), 64)

    with pytest.raises(HTTPException) as refusal:
        async with spooled_form(CONTENT_TYPE, stream, 1024):
            pass

    assert refusal.value.status_code == 400


class Spool:
    """Records the temporary files the module opens."""

    def __init__(self) -> None:
        self.files: list[BinaryIO] = []

    def __call__(self) -> BinaryIO:
        file = tempfile.TemporaryFile()  # noqa: SIM115 - the code under test closes it
        self.files.append(file)
        return file


@pytest.fixture
def spool(monkeypatch: pytest.MonkeyPatch) -> Spool:
    recorder = Spool()
    monkeypatch.setattr(uploads, "TemporaryFile", recorder)
    return recorder


async def test_the_temporary_file_is_closed_when_the_block_ends(spool: Spool) -> None:
    content = body(file_part(STATEMENT))

    async with spooled_form(CONTENT_TYPE, in_chunks(content, 64), 1024):
        assert not spool.files[0].closed

    assert [file.closed for file in spool.files] == [True]


async def test_the_temporary_file_is_closed_when_the_block_fails(spool: Spool) -> None:
    content = body(file_part(STATEMENT))

    with pytest.raises(RuntimeError):
        async with spooled_form(CONTENT_TYPE, in_chunks(content, 64), 1024):
            raise RuntimeError

    assert [file.closed for file in spool.files] == [True]


async def test_the_temporary_file_is_closed_when_the_file_is_too_large(
    spool: Spool,
) -> None:
    content = body(file_part(b"x" * 4096))

    with pytest.raises(ApiError):
        async with spooled_form(CONTENT_TYPE, in_chunks(content, 64), 1024):
            pass

    assert [file.closed for file in spool.files] == [True]

"""Spooling an upload while its multipart body streams in.

Starlette's form parser writes the whole file before the route runs. This one hashes
and counts the file as it arrives, so a file over the limit is refused before the
rest of the body is read (docs/import-pipeline.md#intake-and-object-storage).
"""

import hashlib
from collections.abc import AsyncGenerator, AsyncIterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from http import HTTPStatus
from tempfile import TemporaryFile
from typing import BinaryIO

from fastapi.concurrency import run_in_threadpool
from python_multipart.exceptions import FormParserError
from python_multipart.multipart import MultipartParser, parse_options_header
from starlette.exceptions import HTTPException

from src.api.errors import ApiError
from src.common.errors import FILE_TOO_LARGE

FILE_FIELD = "file"
# Room for the boundaries, the part headers and the small fields around the file.
# The parts other than the file are held in memory, so they may not take more.
FORM_OVERHEAD_BYTES = 65_536
OCTET_STREAM = "application/octet-stream"
_MULTIPART = b"multipart/form-data"


@dataclass(frozen=True, slots=True)
class SpooledFile:
    """The ``file`` part in a temporary file, positioned at its start."""

    file: BinaryIO
    size: int
    sha256: bytes
    filename: str
    content_type: str


@dataclass(frozen=True, slots=True)
class SpooledForm:
    """The ``file`` part and every other part by name. Another part that sent a file
    has an empty value: its bytes are never kept."""

    fields: dict[str, str]
    file: SpooledFile | None


@dataclass(slots=True)
class _Part:
    name: str
    filename: str | None
    content_type: str
    value: bytearray


class _Spool:
    """Collects the parser's events for one chunk of the body, then acts on them."""

    def __init__(self, temporary: BinaryIO, max_file_bytes: int) -> None:
        self._temporary = temporary
        self._max_file_bytes = max_file_bytes
        self._header_field = bytearray()
        self._header_value = bytearray()
        self._headers: dict[bytes, bytes] = {}
        self._part: _Part | None = None
        self._spooling = False
        self._file_seen = False
        self._file_data: list[bytes] = []
        self._overhead = 0
        self.fields: dict[str, str] = {}
        self.file: SpooledFile | None = None
        self.size = 0
        self.sha256 = hashlib.sha256()
        self.ended = False

    def parser(self, boundary: bytes) -> MultipartParser:
        return MultipartParser(
            boundary,
            {
                "on_part_begin": self._headers.clear,
                "on_header_field": self._on_header_field,
                "on_header_value": self._on_header_value,
                "on_header_end": self._on_header_end,
                "on_headers_finished": self._on_headers_finished,
                "on_part_data": self._on_part_data,
                "on_part_end": self._on_part_end,
                "on_end": self._on_end,
            },
        )

    async def write_file_data(self) -> None:
        """Write what the last chunk brought of the file, outside the event loop."""
        for data in self._file_data:
            await run_in_threadpool(self._temporary.write, data)
        self._file_data.clear()

    def _on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._count_overhead(end - start)
        self._header_field += data[start:end]

    def _on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._count_overhead(end - start)
        self._header_value += data[start:end]

    def _count_overhead(self, size: int) -> None:
        """Every byte but the file's: headers, names, values and refused files."""
        self._overhead += size
        if self._overhead > FORM_OVERHEAD_BYTES:
            raise _file_too_large()

    def _on_header_end(self) -> None:
        self._headers[bytes(self._header_field).lower()] = bytes(self._header_value)
        self._header_field.clear()
        self._header_value.clear()

    def _on_headers_finished(self) -> None:
        _, disposition = parse_options_header(
            self._headers.get(b"content-disposition", b"")
        )
        filename = disposition.get(b"filename")
        content_type = parse_options_header(self._headers.get(b"content-type"))[0]
        self._part = _Part(
            name=_text(disposition.get(b"name", b"")),
            filename=None if filename is None else _text(filename),
            content_type=_text(content_type) or OCTET_STREAM,
            value=bytearray(),
        )
        # Only the first file sent as ``file`` is kept. A second is a field to refuse.
        self._spooling = (
            self._part.name == FILE_FIELD
            and self._part.filename is not None
            and not self._file_seen
        )
        self._file_seen |= self._spooling

    def _on_part_data(self, data: bytes, start: int, end: int) -> None:
        part = self._part
        if part is None:
            return
        piece = data[start:end]
        if self._spooling:
            self.size += len(piece)
            if self.size > self._max_file_bytes:
                raise _file_too_large()
            self.sha256.update(piece)
            self._file_data.append(piece)
            return
        self._count_overhead(len(piece))
        if part.filename is None:
            part.value += piece

    def _on_part_end(self) -> None:
        part = self._part
        if part is None:
            return
        if self._spooling:
            self.file = SpooledFile(
                self._temporary,
                self.size,
                self.sha256.digest(),
                part.filename or "",
                part.content_type,
            )
        else:
            self.fields[part.name] = _text(bytes(part.value))
        self._part = None
        self._spooling = False

    def _on_end(self) -> None:
        self.ended = True


@asynccontextmanager
async def spooled_form(
    content_type: str, body: AsyncIterable[bytes], max_file_bytes: int
) -> AsyncGenerator[SpooledForm]:
    """Read a ``multipart/form-data`` body, its ``file`` part into a temporary file.

    The file is unlinked as it is made, so closing it, on every way out of the
    block, deletes it. A body of another type has no parts. Over the limit:
    ``413 file_too_large``. A malformed or truncated body, or a multipart one
    without a boundary: ``400``.
    """
    media_type, parameters = parse_options_header(content_type)
    if media_type != _MULTIPART:
        yield SpooledForm({}, None)
        return
    boundary = parameters.get(b"boundary")
    if not boundary:
        raise HTTPException(HTTPStatus.BAD_REQUEST)
    with TemporaryFile() as temporary:
        spool = _Spool(temporary, max_file_bytes)
        await _parse(spool, boundary, body)
        await run_in_threadpool(temporary.seek, 0)
        yield SpooledForm(spool.fields, spool.file)


async def _parse(spool: _Spool, boundary: bytes, body: AsyncIterable[bytes]) -> None:
    """The spool refuses a part as it arrives. Here, whatever else came, such as the
    boundaries of many empty parts, may not pass the overhead either."""
    try:
        parser = spool.parser(boundary)
        received = 0
        async for chunk in body:
            received += len(chunk)
            parser.write(chunk)
            await spool.write_file_data()
            if received - spool.size > FORM_OVERHEAD_BYTES:
                raise _file_too_large()
        parser.finalize()
    except FormParserError:
        raise HTTPException(HTTPStatus.BAD_REQUEST) from None
    if not spool.ended:
        raise HTTPException(HTTPStatus.BAD_REQUEST)


def _text(value: bytes) -> str:
    """PostgreSQL text can't hold NUL, and a name is only shown back."""
    return value.decode(errors="replace").replace("\x00", "\N{REPLACEMENT CHARACTER}")


def _file_too_large() -> ApiError:
    return ApiError(
        HTTPStatus.CONTENT_TOO_LARGE,
        FILE_TOO_LARGE,
        "The file is larger than this API accepts.",
    )

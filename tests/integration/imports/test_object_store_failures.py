"""How the API's S3 client reads a store that fails, with no S3 store at all."""

import io
import threading
from collections.abc import Iterator
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pydantic import SecretStr

from src.common.errors import ObjectStoreUnavailable
from src.config import ObjectStoreSettings
from src.imports.object_store import OriginalStore, S3OriginalStore


class NotFoundEverywhere(BaseHTTPRequestHandler):
    """A bare 404 to every request, as a proxy in front of no store can give."""

    protocol_version = "HTTP/1.1"

    def answer(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.send_response(HTTPStatus.NOT_FOUND)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_PUT = do_HEAD = do_DELETE = do_POST = answer

    def log_message(self, format: str, *args: object) -> None:
        """Quiet: pytest shows a failing test's own output."""


@pytest.fixture(scope="module")
def nothing_but_404() -> Iterator[OriginalStore]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), NotFoundEverywhere)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield S3OriginalStore(
        ObjectStoreSettings(
            endpoint_url=f"http://127.0.0.1:{server.server_address[1]}",
            region="garage",
            bucket="portled-originals",
            access_key_id="portled-api",
            secret_access_key=SecretStr("not-a-real-secret"),
        )
    )
    server.shutdown()
    server.server_close()


async def test_a_bare_404_to_a_put_means_the_store_is_unavailable(
    nothing_but_404: OriginalStore,
) -> None:
    with pytest.raises(ObjectStoreUnavailable):
        await nothing_but_404.put("x", io.BytesIO(b"x"), 1, bytes(32))


async def test_a_bare_404_to_a_listing_means_the_store_is_unavailable(
    nothing_but_404: OriginalStore,
) -> None:
    with pytest.raises(ObjectStoreUnavailable):
        _ = [listed async for listed in nothing_but_404.keys("owners/")]


async def test_a_bare_404_to_a_delete_means_the_store_is_unavailable(
    nothing_but_404: OriginalStore,
) -> None:
    with pytest.raises(ObjectStoreUnavailable):
        await nothing_but_404.delete("x")


async def test_a_bare_404_to_a_lookup_is_no_answer_about_the_object(
    nothing_but_404: OriginalStore,
) -> None:
    """The bucket gets the same 404, so it isn't there to answer for."""
    with pytest.raises(ObjectStoreUnavailable):
        await nothing_but_404.head("x")

"""How the API's S3 client reads a store that fails, with no S3 store at all."""

import contextlib
import io
import threading
from collections.abc import Iterator
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import anyio
import anyio.to_thread
import pytest
from pydantic import SecretStr

from src.common.errors import ObjectStoreUnavailable
from src.config import ObjectStoreSettings
from src.imports.object_store import (
    STORE_THREADS,
    OriginalStore,
    S3OriginalStore,
    store_threads,
)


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


class Held:
    """Holds every request until released, counting the requests it holds, and
    says when ``expected`` of them have arrived."""

    def __init__(self, expected: int) -> None:
        self.release = threading.Event()
        self.all_arrived = threading.Event()
        self._expected = expected
        self._lock = threading.Lock()
        self._count = 0

    def arrived(self) -> None:
        with self._lock:
            self._count += 1
            if self._count >= self._expected:
                self.all_arrived.set()

    @property
    def count(self) -> int:
        with self._lock:
            return self._count


@pytest.fixture
def held() -> Iterator[tuple[OriginalStore, Held]]:
    """A store that answers nothing until the test releases it."""
    holding = Held(expected=STORE_THREADS)

    class HoldEverything(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def answer(self) -> None:
            holding.arrived()
            holding.release.wait(timeout=30)
            self.send_response(HTTPStatus.NOT_FOUND)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_HEAD = answer

        def log_message(self, format: str, *args: object) -> None:
            """Quiet: pytest shows a failing test's own output."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), HoldEverything)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield (
        S3OriginalStore(
            ObjectStoreSettings(
                endpoint_url=f"http://127.0.0.1:{server.server_address[1]}",
                region="garage",
                bucket="portled-originals",
                access_key_id="portled-api",
                secret_access_key=SecretStr("not-a-real-secret"),
            )
        ),
        holding,
    )
    holding.release.set()
    server.shutdown()
    server.server_close()


async def head_of_nothing(store: OriginalStore) -> None:
    with contextlib.suppress(ObjectStoreUnavailable):
        await store.head("x")


async def test_a_slow_store_takes_none_of_the_threads_token_validation_needs(
    held: tuple[OriginalStore, Held],
) -> None:
    """Store calls wait on a limiter of their own, so more of them than the default
    limiter has threads leave its threads free. Once the store holds as many calls
    as the limiter lets through, the limiter shows every other call waiting."""
    store, holding = held
    default_threads = anyio.to_thread.current_default_thread_limiter()
    made = int(default_threads.total_tokens) + 1

    async with anyio.create_task_group() as calls:
        try:
            for _ in range(made):
                calls.start_soon(head_of_nothing, store)
            arrived = await anyio.to_thread.run_sync(holding.all_arrived.wait, 10)
            limiter = store_threads().statistics()

            assert arrived
            assert (limiter.borrowed_tokens, limiter.tasks_waiting) == (
                STORE_THREADS,
                made - STORE_THREADS,
            )
            assert holding.count == STORE_THREADS
            assert default_threads.borrowed_tokens == 0
            with anyio.fail_after(5):
                assert await anyio.to_thread.run_sync(lambda: "free") == "free"
        finally:
            holding.release.set()

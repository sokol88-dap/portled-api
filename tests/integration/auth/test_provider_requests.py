"""One request to the identity provider: only a ``200`` whose ``Content-Length``
bytes all arrived counts, and the whole request, host lookup included, ends at
its deadline, on one shared worker (docs/security.md#signing-keys).

Each test serves exact bytes from a socket on loopback, so it can send what a
real server would only send by mistake: a body cut short, a body without a
frame, or bytes so slow that no single read times out.
"""

import json
import socket
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager

import pytest

from src.auth.signing_keys import ProviderRequestFailed, fetch_json

DOCUMENT = json.dumps({"issuer": "https://identity.example/realms/a"}).encode()
TIMEOUT = 1
# How much later than the deadline the request may end: thread scheduling only.
SLACK = 1


@contextmanager
def raw_server(response: bytes, drip: float = 0) -> Generator[str]:
    """Serve ``response`` to one connection, after reading its first bytes, then
    close it. ``drip`` sends it one byte at a time, that many seconds apart.
    Yields the server's address, ``127.0.0.1:<port>``."""
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]

    def serve() -> None:
        try:
            connection, _ = listener.accept()
        except OSError:
            return
        with connection:
            try:
                connection.recv(65536)
                pieces = (
                    [response[i : i + 1] for i in range(len(response))]
                    if drip
                    else [response]
                )
                for piece in pieces:
                    time.sleep(drip)
                    connection.sendall(piece)
            # The client hung up first, as its deadline makes it.
            except OSError:
                pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield f"127.0.0.1:{port}"
    finally:
        listener.close()
        thread.join(timeout=5)


def http_response(head: str, body: bytes = b"") -> bytes:
    return f"HTTP/1.1 {head}\r\n\r\n".encode() + body


def chunked(body: bytes) -> bytes:
    return f"{len(body):x}\r\n".encode() + body + b"\r\n"


def failure(url: str) -> tuple[str, float]:
    """Why fetching ``url`` fails, and how long it took."""
    started = time.monotonic()
    with pytest.raises(ProviderRequestFailed) as failed:
        fetch_json(url, TIMEOUT)
    return failed.value.reason, time.monotonic() - started


def test_a_whole_body_with_its_length_is_read() -> None:
    response = http_response(f"200 OK\r\nContent-Length: {len(DOCUMENT)}", DOCUMENT)

    with raw_server(response) as address:
        assert fetch_json(f"http://{address}/doc", TIMEOUT) == json.loads(DOCUMENT)


@pytest.mark.parametrize(
    "body",
    [
        chunked(DOCUMENT[:10]) + chunked(DOCUMENT[10:]) + b"0\r\n\r\n",
        # A padded size line, 0000001a, cut after its zeros: http.client would
        # read it as the last chunk, and take the body for whole.
        chunked(DOCUMENT) + b"0000",
        # The last chunk without the empty line that ends its trailer.
        chunked(DOCUMENT) + b"0\r\n",
    ],
    ids=["whole", "cut-in-a-size-line", "cut-in-the-trailer"],
)
def test_a_chunked_body_is_refused_whole_or_cut(body: bytes) -> None:
    """Its end can't be told from a cut with certainty, so only a declared
    length is trusted."""
    response = http_response("200 OK\r\nTransfer-Encoding: chunked", body)

    with raw_server(response) as address:
        assert failure(f"http://{address}/doc")[0] == "no_content_length"


def test_a_body_shorter_than_its_length_fails_even_if_it_parses() -> None:
    """The connection closes early. What arrived is valid JSON, but not the
    whole document."""
    response = http_response(
        f"200 OK\r\nContent-Length: {len(DOCUMENT) + 50}", DOCUMENT
    )

    with raw_server(response) as address:
        assert failure(f"http://{address}/doc")[0] == "unreachable"


def test_a_body_without_a_length_or_chunks_fails() -> None:
    """It ends where the connection does, so a cut can't be told from its end."""
    response = http_response("200 OK\r\nConnection: close", DOCUMENT)

    with raw_server(response) as address:
        assert failure(f"http://{address}/doc")[0] == "no_content_length"


def test_a_declared_length_over_the_limit_fails_before_the_body_is_read() -> None:
    response = http_response("200 OK\r\nContent-Length: 2000000", b"{")

    with raw_server(response) as address:
        reason, took = failure(f"http://{address}/doc")

    assert reason == "document_too_large"
    assert took < TIMEOUT


@pytest.mark.parametrize(
    "head",
    [
        "302 Found\r\nLocation: http://127.0.0.1:1/doc\r\nContent-Length: 0",
        "204 No Content",
    ],
    ids=["redirect", "no-content"],
)
def test_any_other_status_than_200_fails(head: str) -> None:
    with raw_server(http_response(head)) as address:
        assert failure(f"http://{address}/doc")[0] == "unexpected_status"


def test_headers_sent_byte_by_byte_end_at_the_deadline() -> None:
    """Every byte comes well within a socket's timeout; the headers never end."""
    response = http_response("200 OK\r\n" + "X-Padding: " + "a" * 200, DOCUMENT)

    with raw_server(response, drip=0.05) as address:
        reason, took = failure(f"http://{address}/doc")

    assert reason == "timeout"
    assert took < TIMEOUT + SLACK


def test_a_request_given_up_on_frees_the_worker_at_once() -> None:
    """An HTTP/1.0 answer says it will close the connection, and http.client then
    lets go of the socket. Giving up must still cut the body that is on its
    way, or it would hold the shared worker until its last byte."""
    slow = b"HTTP/1.0 200 OK\r\nContent-Length: 400\r\n\r\n" + b" " * 400
    fast = http_response(f"200 OK\r\nContent-Length: {len(DOCUMENT)}", DOCUMENT)

    with raw_server(slow, drip=0.05) as slow_address, raw_server(fast) as address:
        given_up = failure(f"http://{slow_address}/doc")[0]
        next_one = fetch_json(f"http://{address}/doc", TIMEOUT)

    assert given_up == "timeout"
    assert next_one == json.loads(DOCUMENT)


def test_a_tls_handshake_sent_byte_by_byte_ends_by_the_deadline() -> None:
    """A ServerHello announcing almost 16 KiB, sent a byte at a time. CPython
    gives a handshake one deadline of its own, so the request fails with it or
    with the caller's, whichever comes first, but never later."""
    # A handshake record of 16 KiB, holding a ServerHello of 16 KiB less its
    # 4-byte header, then its first bytes.
    handshake_record = b"\x16\x03\x03\x40\x00" + b"\x02\x00\x3f\xfc" + b"\x03" * 200

    with raw_server(handshake_record, drip=0.05) as address:
        reason, took = failure(f"https://{address}/doc")

    assert reason in {"timeout", "unreachable"}
    assert took < TIMEOUT + SLACK


@contextmanager
def stuck_host_lookup(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """Every host lookup hangs until the block ends, as a resolver that doesn't
    answer would. Then it lets the stuck one go on, so the shared worker is free
    for the next test."""
    real_lookup = socket.getaddrinfo
    released = threading.Event()

    def stuck_lookup(*args: object, **kwargs: object) -> object:
        released.wait(timeout=30)
        return real_lookup("127.0.0.1", 1)

    monkeypatch.setattr(socket, "getaddrinfo", stuck_lookup)
    try:
        yield
    finally:
        monkeypatch.undo()
        released.set()


def request_threads() -> list[threading.Thread]:
    return [
        thread
        for thread in threading.enumerate()
        if thread.name.startswith("oidc-provider-request")
    ]


def test_a_stuck_host_lookup_ends_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No socket timeout covers looking a host up, so only the caller's deadline
    can end it."""
    with stuck_host_lookup(monkeypatch):
        reason, took = failure("http://identity.example/doc")

    assert reason == "timeout"
    assert took < TIMEOUT + SLACK


def test_a_stuck_request_never_adds_a_thread_and_the_next_runs_once_it_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lookup can't be interrupted, so a request the caller gave up on may run
    on. Requests share one worker, so it never piles up threads: the next one
    waits behind it and is cancelled at its own deadline."""
    response = http_response(f"200 OK\r\nContent-Length: {len(DOCUMENT)}", DOCUMENT)

    with raw_server(response) as address:
        with stuck_host_lookup(monkeypatch):
            first = failure("http://identity.example/doc")[0]
            behind_it = failure(f"http://{address}/doc")[0]
            threads_while_stuck = len(request_threads())
        # The stuck lookup has been let go, and the worker is free again.
        after = fetch_json(f"http://{address}/doc", TIMEOUT * 5)

    assert (first, behind_it) == ("timeout", "timeout")
    assert threads_while_stuck == 1
    assert after == json.loads(DOCUMENT)

"""The identity provider's public signing keys, found through OpenID Connect
Discovery and kept in memory (docs/security.md#signing-keys).

Normal requests never wait for the provider: its keys are fetched once and
reused until they are ``cache_lifetime`` old. A token signed with a key the cache
lacks makes the keys be fetched again, so a rotated key is found, but never more
often than ``MIN_REFRESH_INTERVAL``, however many such tokens arrive. While the
provider can't be reached, the keys already fetched stay in use for
``MAX_STALENESS`` more. A JWKS the provider did publish is the truth, even when
it holds no usable key: a key it no longer lists stops working at once.
"""

import json
import logging
import socket
import threading
from collections.abc import Callable, Collection, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from http import HTTPStatus
from http.client import (
    HTTPConnection,
    HTTPException,
    HTTPResponse,
    HTTPSConnection,
    InvalidURL,
)
from typing import cast
from urllib.parse import urlsplit

from jwt import PyJWK
from jwt.exceptions import InvalidKeyError, PyJWKError

from src.common.clock import Clock

logger = logging.getLogger(__name__)

MIN_REFRESH_INTERVAL = timedelta(seconds=30)
# Access tokens live minutes, so an outage longer than this leaves no token
# worth checking, and the keys may have been rotated meanwhile.
MAX_STALENESS = timedelta(hours=1)
# A JWKS or a discovery document is a few kilobytes.
_MAX_DOCUMENT_BYTES = 1_048_576
# Requests to the provider run here, one at a time. A request the caller gave up
# on may still be looking the host up, which nothing can interrupt. With one
# thread, such a request never adds another: the next one waits behind it and,
# if it is still waiting at its own deadline, is cancelled before it starts.
# Keys are fetched at most once per MIN_REFRESH_INTERVAL, so one is enough.
_PROVIDER_REQUESTS = ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="oidc-provider-request"
)

# Fetches a URL, waiting at most the given seconds, and returns its parsed JSON.
type FetchJson = Callable[[str, float], object]


class IdentityProviderUnavailable(Exception):
    """No trusted key can decide the token: the provider can't be reached, or it
    answered with something unusable, and the cached keys can't stand in."""


class UnknownSigningKey(Exception):
    """The provider publishes no signing key with the token's key ID."""


class ProviderRequestFailed(Exception):
    """A request to the provider failed. ``reason`` says how, for the log."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def fetch_json(url: str, timeout: float) -> object:
    """GET ``url`` and parse its body as JSON, or raise ``ProviderRequestFailed``.

    - The whole request takes at most ``timeout`` seconds: looking up the host,
      connecting, the TLS handshake, and every byte of the answer. A socket's
      timeout bounds only each step, so the request runs on the one thread of
      ``_PROVIDER_REQUESTS``, and the caller stops waiting at the deadline and
      cuts the connection.
    - Only a ``200`` whose ``Content-Length`` bytes all arrived counts. A
      redirect fails the request: the keys come only from the URLs configured or
      discovered. A body cut short fails it too, and so does one without a
      ``Content-Length``: the end of a chunked or unframed body can't be told
      from a cut with certainty, so neither is read.
    - HTTPS verifies the provider's certificate and host name.

    It runs on a worker thread, as every request's dependencies do, so it never
    blocks the event loop.
    """
    parts = urlsplit(url) if _is_fetchable(url, {"http", "https"}) else None
    if parts is None or parts.hostname is None:
        raise ProviderRequestFailed("unsupported_url")
    connect = HTTPSConnection if parts.scheme == "https" else HTTPConnection
    try:
        connection = connect(parts.hostname, parts.port, timeout=timeout)
    # A host name no request can carry, such as one with a space.
    except InvalidURL:
        raise ProviderRequestFailed("unsupported_url") from None
    request = _Request(
        connection, f"{parts.path or '/'}{'?' + parts.query if parts.query else ''}"
    )
    pending = _PROVIDER_REQUESTS.submit(request.run)
    try:
        pending.result(timeout)
    except TimeoutError:
        # Not started yet: it never will be. Started: it stops at once, or, if
        # it is still looking the host up, as soon as the lookup returns.
        pending.cancel()
        request.abandon()
        raise ProviderRequestFailed("timeout") from None
    if request.failure is not None:
        raise request.failure
    try:
        return json.loads(request.body)
    except ValueError:
        raise ProviderRequestFailed("not_json") from None


def _is_fetchable(url: str, schemes: Collection[str]) -> bool:
    """Whether ``url`` has one of ``schemes``, names a host, and has a valid port,
    if any. A malformed URL, such as one with a port that isn't a number, is
    not fetchable rather than an error."""
    try:
        parts = urlsplit(url)
        # Reading the port checks it.
        _ = parts.port
    except ValueError:
        return False
    return parts.scheme in schemes and bool(parts.hostname)


class _Request:
    """One GET on its own thread. ``run`` leaves either ``body`` or ``failure``."""

    def __init__(self, connection: HTTPConnection, target: str) -> None:
        self._connection = connection
        self._target = target
        self._abandoned = threading.Event()
        # http.client drops its own reference once a response says it will
        # close the connection, so this one is what abandon() can reach.
        self._sock: socket.socket | None = None
        self.body = b""
        self.failure: ProviderRequestFailed | None = None

    def run(self) -> None:
        if self._abandoned.is_set():
            return
        try:
            self._connection.connect()
            self._sock = self._connection.sock
            # The caller may have given up while the host was looked up.
            if self._abandoned.is_set():
                return
            self._connection.request(
                "GET", self._target, headers={"Accept": "application/json"}
            )
            response = self._connection.getresponse()
            if response.status != HTTPStatus.OK:
                raise ProviderRequestFailed("unexpected_status")
            self.body = _whole_body(response)
        except ProviderRequestFailed as failure:
            self.failure = failure
        # A socket error or timeout is an OSError. A response cut short is an
        # HTTPException, as is a malformed one.
        except OSError, HTTPException:
            self.failure = ProviderRequestFailed("unreachable")
        finally:
            self._connection.close()
            if self._sock is not None:
                self._sock.close()

    def abandon(self) -> None:
        """Stop the request: wake a read blocked on its socket, which merely
        closing the socket may not do. If the socket isn't open yet, ``run``
        sees the flag once it is, and stops there."""
        self._abandoned.set()
        # While connecting, only http.client holds the socket.
        sock = self._sock or self._connection.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                # Already closed: the request has ended anyway.
                pass


def _whole_body(response: HTTPResponse) -> bytes:
    """The ``Content-Length`` bytes of the body, or raise: ``IncompleteRead`` if
    fewer arrive, and ``ProviderRequestFailed`` if there is no length, or it is
    larger than a document may be.

    http.client takes a chunked body that ends inside a chunk's size or its
    trailer for a whole one, so only a declared length is trusted.
    """
    if response.length is None:
        raise ProviderRequestFailed("no_content_length")
    if response.length > _MAX_DOCUMENT_BYTES:
        raise ProviderRequestFailed("document_too_large")
    # Read without a limit: only then does a short body raise.
    return response.read()


def signing_keys(jwks: object, algorithms: Collection[str]) -> dict[str, PyJWK]:
    """The keys of a JWKS that may verify an access token, by key ID.

    A key the provider meant for something else (``use`` other than ``sig``, or
    ``key_ops`` without ``verify``), a key without an ID and a key of an
    algorithm that isn't allowed are left out. A key without ``alg`` gets the
    algorithm its key type implies, such as RS256 for RSA. A key that names an
    algorithm that isn't allowed is left out before it is parsed.
    """
    entries = _member(jwks, "keys")
    if not isinstance(entries, list):
        raise ProviderRequestFailed("invalid_jwks")
    keys: dict[str, PyJWK] = {}
    for entry in cast(list[object], entries):
        if not isinstance(entry, dict):
            continue
        jwk = cast(dict[str, object], entry)
        key_id = jwk.get("kid")
        if not _verifies(jwk) or not isinstance(key_id, str) or not key_id:
            continue
        # PyJWK expects strings here, and raises TypeError for anything else.
        if not all(isinstance(jwk.get(name, ""), str) for name in ("kty", "alg")):
            continue
        if "alg" in jwk and jwk["alg"] not in algorithms:
            continue
        try:
            key = PyJWK(jwk)
        # One key PyJWK can't read never costs the others: it is left out. A
        # key without a member it needs can raise KeyError.
        except PyJWKError, InvalidKeyError, KeyError, ValueError, TypeError:
            continue
        if key.algorithm_name in algorithms:
            keys[key_id] = key
    return keys


def _verifies(jwk: Mapping[str, object]) -> bool:
    """Whether the provider lets the key verify signatures (RFC 7517 sections
    4.2 and 4.3). A key that says neither is taken as a signing key."""
    if jwk.get("use", "sig") != "sig":
        return False
    key_ops = jwk.get("key_ops")
    return key_ops is None or (
        isinstance(key_ops, list) and "verify" in cast(list[object], key_ops)
    )


@dataclass(frozen=True, slots=True)
class _Fetched:
    """The keys of one successful fetch. It is replaced whole, so a request that
    reads it without the lock sees one consistent fetch."""

    keys: Mapping[str, PyJWK] = field(default_factory=dict[str, PyJWK])
    fetched_at: datetime | None = None


class SigningKeys:
    """The provider's signing keys, read from the ``jwks_uri`` of its discovery
    document.

    The discovery document must name exactly ``issuer``. Both URLs are trusted
    configuration or come from that document, never from a token.
    """

    def __init__(
        self,
        *,
        discovery_url: str,
        issuer: str,
        algorithms: Collection[str],
        cache_lifetime: timedelta,
        timeout: float,
        clock: Clock,
        fetch: FetchJson = fetch_json,
    ) -> None:
        self._discovery_url = discovery_url
        self._issuer = issuer
        self._algorithms = frozenset(algorithms)
        self._cache_lifetime = cache_lifetime
        self._timeout = timeout
        self._clock = clock
        self._fetch = fetch
        self._lock = threading.Lock()
        self._fetched = _Fetched()
        self._attempted_at: datetime | None = None
        self._last_attempt_failed = False

    def key(self, key_id: str) -> PyJWK:
        """The trusted key with ``key_id``.

        Raise ``UnknownSigningKey`` if the provider has no such key, and
        ``IdentityProviderUnavailable`` if no trusted keys can tell.
        """
        fetched = self._fetched
        if self._is_fresh(fetched) and key_id in fetched.keys:
            return fetched.keys[key_id]
        # One request fetches. The others wait for it rather than ask again.
        with self._lock:
            now = self._clock.now()
            if key_id not in self._fetched.keys or not self._is_fresh(self._fetched):
                self._refresh(now)
            fetched = self._fetched
            if fetched.fetched_at is None or (
                now - fetched.fetched_at >= self._cache_lifetime + MAX_STALENESS
            ):
                raise IdentityProviderUnavailable()
            if key_id in fetched.keys:
                return fetched.keys[key_id]
            # The provider couldn't be asked, so the key may exist unseen.
            if self._last_attempt_failed:
                raise IdentityProviderUnavailable()
            raise UnknownSigningKey()

    def _is_fresh(self, fetched: _Fetched) -> bool:
        return fetched.fetched_at is not None and (
            self._clock.now() - fetched.fetched_at < self._cache_lifetime
        )

    def _refresh(self, now: datetime) -> None:
        """Fetch the keys again, unless the last attempt was too recent. A failure
        keeps the keys already fetched."""
        if self._attempted_at is not None and (
            now - self._attempted_at < MIN_REFRESH_INTERVAL
        ):
            return
        self._attempted_at = now
        try:
            keys = self._fetch_keys()
        except ProviderRequestFailed as failure:
            self._last_attempt_failed = True
            # The next attempt waits from now: a request that took its whole
            # timeout must not let the requests queued behind it ask again at
            # once, rather than use the keys already cached.
            self._attempted_at = self._clock.now()
            logger.warning(
                "oidc.signing_keys_unavailable", extra={"reason": failure.reason}
            )
            return
        self._last_attempt_failed = False
        self._fetched = _Fetched(keys, now)
        if keys:
            logger.info("oidc.signing_keys_fetched", extra={"key_count": len(keys)})
        else:
            # The provider answered: tokens of the keys it dropped stop passing.
            logger.warning("oidc.no_signing_keys")

    def _fetch_keys(self) -> dict[str, PyJWK]:
        discovery = self._fetch(self._discovery_url, self._timeout)
        if _member(discovery, "issuer") != self._issuer:
            raise ProviderRequestFailed("issuer_mismatch")
        jwks_uri = _member(discovery, "jwks_uri")
        if not isinstance(jwks_uri, str) or not self._may_fetch_from(jwks_uri):
            raise ProviderRequestFailed("invalid_jwks_uri")
        return signing_keys(self._fetch(jwks_uri, self._timeout), self._algorithms)

    def _may_fetch_from(self, jwks_uri: str) -> bool:
        """Whether ``jwks_uri`` is a URL the keys may be fetched from. An https
        discovery document may point only at https keys."""
        allowed = {"https"}
        if urlsplit(self._discovery_url).scheme == "http":
            allowed.add("http")
        return _is_fetchable(jwks_uri, allowed)


def _member(document: object, name: str) -> object:
    """``document[name]`` if the document is a JSON object, else ``None``."""
    if not isinstance(document, dict):
        return None
    return cast(dict[str, object], document).get(name)

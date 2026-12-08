"""The provider's signing keys, found through OpenID Connect Discovery and cached.

A key the cache lacks triggers a refetch, at most every ``MIN_REFRESH_INTERVAL``.
While the provider is down, cached keys serve ``MAX_STALENESS`` longer. A JWKS
the provider did publish is the truth: a key it no longer lists stops at once.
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
MAX_STALENESS = timedelta(hours=1)
_MAX_DOCUMENT_BYTES = 1_048_576
# One thread: a host lookup can't be interrupted, so an abandoned request makes
# the next one wait, and cancel itself at its deadline, instead of piling up.
_PROVIDER_REQUESTS = ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="oidc-provider-request"
)

type FetchJson = Callable[[str, float], object]


class IdentityProviderUnavailable(Exception):
    """No trusted key can decide: the provider failed and the cache can't stand in."""


class UnknownSigningKey(Exception):
    """The provider publishes no signing key with the token's key ID."""


class ProviderRequestFailed(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def fetch_json(url: str, timeout: float) -> object:
    """GET ``url`` and parse its JSON, or raise ``ProviderRequestFailed``.

    A socket timeout bounds only each step, so the caller enforces the deadline.
    Only a 200 with a complete ``Content-Length`` body counts. Redirects fail, so
    keys come only from the configured or discovered URLs.
    """
    parts = urlsplit(url) if _is_fetchable(url, {"http", "https"}) else None
    if parts is None or parts.hostname is None:
        raise ProviderRequestFailed("unsupported_url")
    connect = HTTPSConnection if parts.scheme == "https" else HTTPConnection
    try:
        connection = connect(parts.hostname, parts.port, timeout=timeout)
    except InvalidURL:
        raise ProviderRequestFailed("unsupported_url") from None
    request = _Request(
        connection, f"{parts.path or '/'}{'?' + parts.query if parts.query else ''}"
    )
    pending = _PROVIDER_REQUESTS.submit(request.run)
    try:
        pending.result(timeout)
    except TimeoutError:
        # A queued request never starts; a running one stops once its lookup returns.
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
    try:
        parts = urlsplit(url)
        # Reading the port validates it.
        _ = parts.port
    except ValueError:
        return False
    return parts.scheme in schemes and bool(parts.hostname)


class _Request:
    def __init__(self, connection: HTTPConnection, target: str) -> None:
        self._connection = connection
        self._target = target
        self._abandoned = threading.Event()
        # http.client drops its reference on a closing response; abandon() needs one.
        self._sock: socket.socket | None = None
        self.body = b""
        self.failure: ProviderRequestFailed | None = None

    def run(self) -> None:
        if self._abandoned.is_set():
            return
        try:
            self._connection.connect()
            self._sock = self._connection.sock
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
        except OSError, HTTPException:
            self.failure = ProviderRequestFailed("unreachable")
        finally:
            self._connection.close()
            if self._sock is not None:
                self._sock.close()

    def abandon(self) -> None:
        """Shut the socket down: merely closing it may not wake a blocked read."""
        self._abandoned.set()
        sock = self._sock or self._connection.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                # Already closed: the request has ended anyway.
                pass


def _whole_body(response: HTTPResponse) -> bytes:
    """Read a body of declared length only: http.client takes some chunked bodies
    cut short for whole ones."""
    if response.length is None:
        raise ProviderRequestFailed("no_content_length")
    if response.length > _MAX_DOCUMENT_BYTES:
        raise ProviderRequestFailed("document_too_large")
    # Read without a limit: only then does a short body raise.
    return response.read()


def signing_keys(jwks: object, algorithms: Collection[str]) -> dict[str, PyJWK]:
    """The JWKS keys that may verify an access token, by key ID.

    Keys for another use, without an ID, or of a disallowed algorithm are left out.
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
        if not all(isinstance(jwk.get(name, ""), str) for name in ("kty", "alg")):
            continue
        if "alg" in jwk and jwk["alg"] not in algorithms:
            continue
        try:
            key = PyJWK(jwk)
        except PyJWKError, InvalidKeyError, KeyError, ValueError, TypeError:
            continue
        if key.algorithm_name in algorithms:
            keys[key_id] = key
    return keys


def _verifies(jwk: Mapping[str, object]) -> bool:
    """RFC 7517 sections 4.2 and 4.3. A key that says neither is a signing key."""
    if jwk.get("use", "sig") != "sig":
        return False
    key_ops = jwk.get("key_ops")
    return key_ops is None or (
        isinstance(key_ops, list) and "verify" in cast(list[object], key_ops)
    )


@dataclass(frozen=True, slots=True)
class _Fetched:
    """Replaced whole, so a read without the lock sees one consistent fetch."""

    keys: Mapping[str, PyJWK] = field(default_factory=dict[str, PyJWK])
    fetched_at: datetime | None = None


class SigningKeys:
    """Keys from the discovery document's ``jwks_uri``, never from a token."""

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
        fetched = self._fetched
        if self._is_fresh(fetched) and key_id in fetched.keys:
            return fetched.keys[key_id]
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
        if self._attempted_at is not None and (
            now - self._attempted_at < MIN_REFRESH_INTERVAL
        ):
            return
        self._attempted_at = now
        try:
            keys = self._fetch_keys()
        except ProviderRequestFailed as failure:
            self._last_attempt_failed = True
            # Wait from now, so requests queued behind a timeout don't retry at once.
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
        """An https discovery document may point only at https keys."""
        allowed = {"https"}
        if urlsplit(self._discovery_url).scheme == "http":
            allowed.add("http")
        return _is_fetchable(jwks_uri, allowed)


def _member(document: object, name: str) -> object:
    if not isinstance(document, dict):
        return None
    return cast(dict[str, object], document).get(name)

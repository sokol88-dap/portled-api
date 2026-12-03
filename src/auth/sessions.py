"""Browser sessions: signing in, resolving the session cookie and signing out
(docs/security.md#sessions-and-cookies)."""

import base64
import hashlib
import secrets
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from src.auth import repository
from src.auth.passwords import hash_password, needs_rehash, password_matches
from src.auth.rate_limit import LoginThrottle
from src.auth.repository import NewSession, StoredCredentials, UserStatus
from src.auth.service import InvalidLogin, normalize_login
from src.common.clock import Clock
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork

# last_seen_at is written at most this often, so most requests write nothing.
_LAST_SEEN_RESOLUTION = timedelta(minutes=5)


class InvalidCredentials(Exception):
    """The login and password don't match, the login is unknown, or the user is
    disabled. Which one is never told."""


class RateLimited(Exception):
    """Too many failed sign-ins for the login or the client address."""

    def __init__(self, retry_after: int) -> None:
        super().__init__(f"retry after {retry_after} s")
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True)
class SessionPolicy:
    lifetime: timedelta
    idle_timeout: timedelta

    @property
    def last_seen_resolution(self) -> timedelta:
        """How often last_seen_at is written at most: every 5 minutes, or twice
        per idle timeout when that is shorter, so activity always keeps a session
        alive."""
        return min(_LAST_SEEN_RESOLUTION, self.idle_timeout / 2)


@dataclass(frozen=True, slots=True)
class SignInAttempt:
    login: str
    password: str
    client_address: str
    # The session cookie the browser already had, which signing in ends.
    carried_secret: str | None


@dataclass(frozen=True, slots=True)
class Identity:
    """Who a request comes from."""

    owner_id: OwnerId
    session_id: UUID
    login: str


class BrowserSessions:
    def __init__(
        self,
        uow: UnitOfWork,
        clock: Clock,
        policy: SessionPolicy,
        throttle: LoginThrottle,
    ) -> None:
        self._uow = uow
        self._clock = clock
        self._policy = policy
        self._throttle = throttle

    def sign_in(self, attempt: SignInAttempt) -> str:
        """Start a new session and return the secret for its cookie.

        Raise ``RateLimited`` while the login or the address is at its limit, even
        if the password is right, and ``InvalidCredentials`` for any other refusal.
        """
        login_normalized = _normalized_or_none(attempt.login)
        admission = self._throttle.admit(login_normalized, attempt.client_address)
        if admission.retry_after is not None:
            raise RateLimited(admission.retry_after)
        credentials = self._verified_credentials(login_normalized, attempt.password)
        if login_normalized is None or credentials is None:
            raise InvalidCredentials()
        self._throttle.forgive(login_normalized, admission)
        self._rehash_if_outdated(credentials, attempt.password)
        # The new session first: if it can't be made, the browser keeps the one
        # it carried rather than losing both.
        secret = self._start_session(credentials.user_id)
        if attempt.carried_secret is not None:
            self._end_carried_session(attempt.carried_secret)
        return secret

    def resolve(self, secret: str) -> Identity | None:
        """The identity of the session whose cookie holds ``secret``, or ``None``
        if it is unknown, revoked, expired or idle, or its user is disabled."""
        digest = _secret_digest(secret)
        if digest is None:
            return None
        now = self._clock.now()
        with self._uow.system_transaction() as session:
            active = repository.resolve_session(
                session, digest, now, self._policy.idle_timeout
            )
        if active is None:
            return None
        resolution = self._policy.last_seen_resolution
        if now - active.last_seen_at >= resolution:
            with self._uow.owner_transaction(active.owner_id) as session:
                repository.touch_session(session, active.session_id, now, resolution)
        return Identity(active.owner_id, active.session_id, active.login)

    def sign_out(self, identity: Identity) -> None:
        with self._uow.owner_transaction(identity.owner_id) as session:
            repository.revoke_session(session, identity.session_id, self._clock.now())

    def _verified_credentials(
        self, login_normalized: str | None, password: str
    ) -> StoredCredentials | None:
        """The user's credentials if ``password`` is theirs and they are active.

        The password is always checked once, against a dummy hash when there is
        no user, so an unknown login takes as long as a wrong password.
        """
        credentials = None
        if login_normalized is not None:
            with self._uow.system_transaction() as session:
                credentials = repository.find_credentials(session, login_normalized)
        stored_hash = None if credentials is None else credentials.password_hash
        if not password_matches(stored_hash, password):
            return None
        if credentials is None or credentials.status != UserStatus.ACTIVE:
            return None
        return credentials

    def _rehash_if_outdated(
        self, credentials: StoredCredentials, password: str
    ) -> None:
        if needs_rehash(credentials.password_hash):
            with self._uow.owner_transaction(credentials.user_id) as session:
                repository.replace_password_hash(session, hash_password(password))

    def _end_carried_session(self, secret: str) -> None:
        """A new sign-in never reuses the session the browser carried, which
        prevents session fixation."""
        carried = self.resolve(secret)
        if carried is not None:
            self.sign_out(carried)

    def _start_session(self, owner_id: OwnerId) -> str:
        secret = secrets.token_bytes(32)
        now = self._clock.now()
        new = NewSession(
            owner_id=owner_id,
            secret_digest=hashlib.sha256(secret).digest(),
            created_at=now,
            expires_at=now + self._policy.lifetime,
        )
        with self._uow.owner_transaction(owner_id) as session:
            repository.insert_session(session, new)
        return base64.urlsafe_b64encode(secret).rstrip(b"=").decode()


def _normalized_or_none(login: str) -> str | None:
    """The normalised login, or ``None`` for one that no user can have."""
    try:
        return normalize_login(login)
    except InvalidLogin:
        return None


def _secret_digest(secret: str) -> bytes | None:
    """The SHA-256 of the 32 bytes the cookie encodes, or ``None`` if the cookie
    isn't base64url."""
    padded = secret + "=" * (-len(secret) % 4)
    try:
        decoded = base64.b64decode(padded, altchars=b"-_", validate=True)
    # binascii.Error for a bad character or padding, and ValueError itself for a
    # character outside ASCII.
    except ValueError:
        return None
    return hashlib.sha256(decoded).digest()

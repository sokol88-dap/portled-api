"""Personal API tokens: issuing, listing, revoking and resolving them
(docs/security.md#personal-api-tokens)."""

import hashlib
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

from src.auth import repository
from src.auth.identity import TokenIdentity
from src.auth.repository import NewToken, TokenSummary
from src.common.clock import Clock
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork

# Makes a leaked token easy for secret scanners to find.
TOKEN_PREFIX = "plt_"
# last_used_at is written at most this often, so most requests write nothing.
_LAST_USED_RESOLUTION = timedelta(minutes=5)


class ExpiryOutOfRange(Exception):
    """The requested expiry is not after now, or is beyond the longest lifetime."""


class UnknownToken(Exception):
    """The owner has no token with this ID. Another owner's token counts as none."""


@dataclass(frozen=True, slots=True)
class TokenPolicy:
    default_lifetime: timedelta
    max_lifetime: timedelta

    def expiry(self, requested: datetime | None, now: datetime) -> datetime:
        """When a token issued at ``now`` expires: at ``requested``, or after the
        default lifetime. Raise ``ExpiryOutOfRange`` unless ``requested`` is
        after ``now`` and at most the longest lifetime away."""
        if requested is None:
            return now + self.default_lifetime
        if not now < requested <= now + self.max_lifetime:
            raise ExpiryOutOfRange()
        return requested


@dataclass(frozen=True, slots=True)
class IssuedToken:
    """A new token. ``secret`` exists only here: the database keeps its digest.
    It is left out of the repr, so a log line or a traceback can't show it."""

    id: UUID
    name: str
    expires_at: datetime
    secret: str = field(repr=False)


class PersonalTokens:
    def __init__(self, uow: UnitOfWork, clock: Clock, policy: TokenPolicy) -> None:
        self._uow = uow
        self._clock = clock
        self._policy = policy

    def issue(
        self, owner_id: OwnerId, name: str, expires_at: datetime | None
    ) -> IssuedToken:
        """Issue a token named ``name``, expiring at ``expires_at`` or after the
        default lifetime."""
        now = self._clock.now()
        expiry = self._policy.expiry(expires_at, now)
        secret = TOKEN_PREFIX + secrets.token_urlsafe(32)
        new = NewToken(
            owner_id=owner_id,
            name=name,
            secret_digest=_secret_digest(secret),
            created_at=now,
            expires_at=expiry,
        )
        with self._uow.owner_transaction(owner_id) as session:
            token_id = repository.insert_token(session, new)
        return IssuedToken(token_id, name, expiry, secret)

    def list_tokens(self, owner_id: OwnerId) -> list[TokenSummary]:
        """Every token of the owner, revoked and expired ones included."""
        with self._uow.owner_transaction(owner_id) as session:
            return repository.list_tokens(session, self._clock.now())

    def revoke(self, owner_id: OwnerId, token_id: UUID) -> None:
        """Revoke the owner's token, so its very next request is refused."""
        with self._uow.owner_transaction(owner_id) as session:
            if not repository.revoke_token(session, token_id, self._clock.now()):
                raise UnknownToken()

    def resolve(self, secret: str) -> TokenIdentity | None:
        """The identity of the token ``secret``, or ``None`` if it is unknown,
        revoked or expired, or its user is disabled."""
        now = self._clock.now()
        with self._uow.system_transaction() as session:
            active = repository.resolve_token(session, _secret_digest(secret), now)
        if active is None:
            return None
        last_used_at = active.last_used_at
        if last_used_at is None or now - last_used_at >= _LAST_USED_RESOLUTION:
            with self._uow.owner_transaction(active.owner_id) as session:
                repository.touch_token(
                    session, active.token_id, now, _LAST_USED_RESOLUTION
                )
        return TokenIdentity(active.owner_id, active.login)


def _secret_digest(secret: str) -> bytes:
    """The SHA-256 the database keeps in place of the token."""
    return hashlib.sha256(secret.encode()).digest()

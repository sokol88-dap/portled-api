"""Queries on users and their credentials. Only this module calls the
``portled.auth_*`` definer functions
(docs/data-model.md#security-definer-functions)."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    case,
    delete,
    func,
    insert,
    or_,
    select,
    text,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.orm import Session

from src.auth.tables import api_tokens, login_throttle, sessions, users
from src.common.ids import OwnerId, new_id


class UserStatus(StrEnum):
    ACTIVE = "active"
    DISABLED = "disabled"


@dataclass(frozen=True, slots=True)
class NewUser:
    id: OwnerId
    login: str
    login_normalized: str
    password_hash: str


class ThrottleScope(StrEnum):
    """What a sign-in limit counts failures by (docs/security.md#rate-limiting)."""

    LOGIN = "login"
    IP = "ip"


@dataclass(frozen=True, slots=True)
class ThrottleKey:
    """One counter of failed sign-ins: a login or a client address, stored as a
    keyed digest, never as itself."""

    scope: ThrottleScope
    digest: bytes


@dataclass(frozen=True, slots=True)
class StoredCredentials:
    """What a sign-in checks the password against."""

    user_id: OwnerId
    password_hash: str
    status: UserStatus


@dataclass(frozen=True, slots=True)
class NewSession:
    owner_id: OwnerId
    secret_digest: bytes
    created_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ActiveSession:
    """A session that is neither revoked, expired nor idle, of an active user."""

    session_id: UUID
    owner_id: OwnerId
    login: str
    last_seen_at: datetime


class TokenStatus(StrEnum):
    ACTIVE = "active"
    EXPIRED = "expired"
    REVOKED = "revoked"


@dataclass(frozen=True, slots=True)
class NewToken:
    owner_id: OwnerId
    name: str
    secret_digest: bytes
    created_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class TokenSummary:
    """A token as ``GET /auth/tokens`` lists it. It never carries the secret or
    its digest."""

    id: UUID
    name: str
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    last_used_at: datetime | None
    status: TokenStatus


@dataclass(frozen=True, slots=True)
class ActiveToken:
    """A token that is neither revoked nor expired, of an active user."""

    token_id: UUID
    owner_id: OwnerId
    login: str
    last_used_at: datetime | None


@dataclass(frozen=True, slots=True)
class FailureCount:
    """The sign-in attempts of one key in its current fixed window that have not
    succeeded, the one being decided included."""

    window_started_at: datetime
    failures: int


@dataclass(frozen=True, slots=True)
class UserSummary:
    """A user as ``users list`` shows it. It never carries the password hash."""

    login: str
    status: UserStatus
    created_at: datetime
    disabled_at: datetime | None


# Called by schema-qualified name: the runtime roles have no search_path.
_FIND_LOGIN = text("SELECT user_id FROM portled.auth_find_login(:login_normalized)")
_FIND_CREDENTIALS = text(
    "SELECT user_id, password_hash, status"
    " FROM portled.auth_find_login(:login_normalized)"
)
_RESOLVE_SESSION = text(
    "SELECT session_id, owner_id, login, last_seen_at"
    " FROM portled.auth_resolve_session(:digest, :checked_at, :idle_timeout)"
)
_RESOLVE_TOKEN = text(
    "SELECT token_id, owner_id, login, last_used_at"
    " FROM portled.auth_resolve_token(:digest, :checked_at)"
)
_LIST_USERS = text(
    "SELECT login, status, created_at, disabled_at FROM portled.auth_list_users()"
)


def insert_user(session: Session, user: NewUser) -> None:
    """Insert ``user``. The session must be in the new user's own owner context,
    because the row policy compares ``id``."""
    session.execute(
        insert(users).values(
            id=user.id,
            login=user.login,
            login_normalized=user.login_normalized,
            password_hash=user.password_hash,
        )
    )


def find_user_id(session: Session, login_normalized: str) -> OwnerId | None:
    """The user whose normalised login is exactly ``login_normalized``, in any
    owner context."""
    user_id = session.scalar(_FIND_LOGIN, {"login_normalized": login_normalized})
    return None if user_id is None else OwnerId(user_id)


def find_credentials(
    session: Session, login_normalized: str
) -> StoredCredentials | None:
    """The credentials of the user whose normalised login is exactly
    ``login_normalized``, in any owner context."""
    row = session.execute(
        _FIND_CREDENTIALS, {"login_normalized": login_normalized}
    ).one_or_none()
    if row is None:
        return None
    return StoredCredentials(
        user_id=OwnerId(row.user_id),
        password_hash=row.password_hash,
        status=UserStatus(row.status),
    )


def replace_password_hash(session: Session, password_hash: str) -> None:
    """Store a new hash of the session owner's password."""
    session.execute(update(users).values(password_hash=password_hash))


def disable_user(session: Session) -> None:
    """Disable the session owner's user. A user already disabled keeps the time it
    was first disabled."""
    session.execute(
        update(users)
        .where(users.c.status == UserStatus.ACTIVE)
        .values(status=UserStatus.DISABLED, disabled_at=func.now())
    )


def list_users(session: Session) -> list[UserSummary]:
    """Every user, ordered by normalised login, in any owner context."""
    return [
        UserSummary(
            login=row.login,
            status=UserStatus(row.status),
            created_at=row.created_at,
            disabled_at=row.disabled_at,
        )
        for row in session.execute(_LIST_USERS)
    ]


def insert_session(session: Session, new: NewSession) -> None:
    """Insert a session, last seen when it was created. The session must be in its
    owner's context."""
    session.execute(
        insert(sessions).values(
            id=new_id(),
            owner_id=new.owner_id,
            secret_digest=new.secret_digest,
            created_at=new.created_at,
            expires_at=new.expires_at,
            last_seen_at=new.created_at,
        )
    )


def resolve_session(
    session: Session, secret_digest: bytes, at: datetime, idle_timeout: timedelta
) -> ActiveSession | None:
    """The active session whose secret has ``secret_digest``, as of ``at``, in any
    owner context."""
    row = session.execute(
        _RESOLVE_SESSION,
        {"digest": secret_digest, "checked_at": at, "idle_timeout": idle_timeout},
    ).one_or_none()
    if row is None:
        return None
    return ActiveSession(
        row.session_id, OwnerId(row.owner_id), row.login, row.last_seen_at
    )


def touch_session(
    session: Session, session_id: UUID, at: datetime, interval: timedelta
) -> None:
    """Record activity at ``at``, unless the session was last seen less than
    ``interval`` before it.

    The row is checked as it is now, so a request that read an older
    ``last_seen_at`` never moves it back past a later one.
    """
    session.execute(
        update(sessions)
        .where(sessions.c.id == session_id, sessions.c.last_seen_at <= at - interval)
        .values(last_seen_at=at)
    )


def revoke_session(session: Session, session_id: UUID, at: datetime) -> None:
    """Revoke the session. One already revoked keeps the time it was first revoked."""
    session.execute(
        update(sessions)
        .where(sessions.c.id == session_id, sessions.c.revoked_at.is_(None))
        .values(revoked_at=at)
    )


def insert_token(session: Session, new: NewToken) -> UUID:
    """Insert a token and return its ID. The session must be in its owner's
    context."""
    token_id = new_id()
    session.execute(
        insert(api_tokens).values(
            id=token_id,
            owner_id=new.owner_id,
            name=new.name,
            secret_digest=new.secret_digest,
            created_at=new.created_at,
            expires_at=new.expires_at,
        )
    )
    return token_id


def list_tokens(session: Session, at: datetime) -> list[TokenSummary]:
    """The session owner's tokens, oldest first, each with its status at ``at``."""
    status = case(
        (api_tokens.c.revoked_at.is_not(None), TokenStatus.REVOKED.value),
        (api_tokens.c.expires_at <= at, TokenStatus.EXPIRED.value),
        else_=TokenStatus.ACTIVE.value,
    )
    rows = session.execute(
        select(
            api_tokens.c.id,
            api_tokens.c.name,
            api_tokens.c.created_at,
            api_tokens.c.expires_at,
            api_tokens.c.revoked_at,
            api_tokens.c.last_used_at,
            status.label("status"),
        )
        # The ID only breaks ties: no ID is assumed to grow with time
        # (docs/decisions/0003-uuidv7-ids.md).
        .order_by(api_tokens.c.created_at, api_tokens.c.id)
    )
    return [
        TokenSummary(
            id=row.id,
            name=row.name,
            created_at=row.created_at,
            expires_at=row.expires_at,
            revoked_at=row.revoked_at,
            last_used_at=row.last_used_at,
            status=TokenStatus(row.status),
        )
        for row in rows
    ]


def revoke_token(session: Session, token_id: UUID, at: datetime) -> bool:
    """Revoke the session owner's token, and say whether the owner has it. One
    already revoked keeps the time it was first revoked."""
    revoked = session.execute(
        update(api_tokens)
        .where(api_tokens.c.id == token_id)
        .values(revoked_at=func.coalesce(api_tokens.c.revoked_at, at))
        .returning(api_tokens.c.id)
    ).one_or_none()
    return revoked is not None


def resolve_token(
    session: Session, secret_digest: bytes, at: datetime
) -> ActiveToken | None:
    """The active token whose secret has ``secret_digest``, as of ``at``, in any
    owner context."""
    row = session.execute(
        _RESOLVE_TOKEN, {"digest": secret_digest, "checked_at": at}
    ).one_or_none()
    if row is None:
        return None
    return ActiveToken(row.token_id, OwnerId(row.owner_id), row.login, row.last_used_at)


def touch_token(
    session: Session, token_id: UUID, at: datetime, interval: timedelta
) -> None:
    """Record a use at ``at``, unless the token was last used less than
    ``interval`` before it. The row is checked as it is now, as for sessions."""
    session.execute(
        update(api_tokens)
        .where(
            api_tokens.c.id == token_id,
            or_(
                api_tokens.c.last_used_at.is_(None),
                api_tokens.c.last_used_at <= at - interval,
            ),
        )
        .values(last_used_at=at)
    )


def count_attempt(
    session: Session, key: ThrottleKey, at: datetime, window: timedelta
) -> FailureCount:
    """Count a sign-in attempt for the key at ``at``, and return the count. A
    window that has ended starts again at ``at``.

    It is one statement, and the row stays locked until the transaction ends,
    so attempts that arrive together each get a count of their own.
    """
    window_ended = login_throttle.c.window_started_at <= at - window
    first_failure = upsert(login_throttle).values(
        scope=key.scope, key_digest=key.digest, window_started_at=at, failures=1
    )
    counted = session.execute(
        first_failure.on_conflict_do_update(
            index_elements=[login_throttle.c.scope, login_throttle.c.key_digest],
            set_={
                "window_started_at": case(
                    (window_ended, at), else_=login_throttle.c.window_started_at
                ),
                "failures": case(
                    (window_ended, 1), else_=login_throttle.c.failures + 1
                ),
            },
        ).returning(login_throttle.c.window_started_at, login_throttle.c.failures)
    ).one()
    return FailureCount(counted.window_started_at, counted.failures)


def uncount_attempt(
    session: Session, key: ThrottleKey, window_started_at: datetime
) -> None:
    """Take back one attempt, which succeeded or was refused, from the window that
    counted it."""
    session.execute(
        update(login_throttle)
        .where(
            *_is_key(key),
            login_throttle.c.window_started_at == window_started_at,
            login_throttle.c.failures > 0,
        )
        .values(failures=login_throttle.c.failures - 1)
    )


def reset_failures(session: Session, key: ThrottleKey) -> None:
    session.execute(delete(login_throttle).where(*_is_key(key)))


def delete_ended_windows(session: Session, ended_by: datetime, limit: int) -> None:
    """Delete up to ``limit`` keys whose window started at or before ``ended_by``,
    oldest first. Such a key would start a new window at its next attempt anyway.

    Rows another transaction holds are skipped rather than waited for.
    """
    ended = (
        select(login_throttle.c.scope, login_throttle.c.key_digest)
        .where(login_throttle.c.window_started_at <= ended_by)
        .order_by(login_throttle.c.window_started_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    session.execute(
        delete(login_throttle).where(
            tuple_(login_throttle.c.scope, login_throttle.c.key_digest).in_(ended)
        )
    )


def _is_key(key: ThrottleKey) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    return (
        login_throttle.c.scope == key.scope,
        login_throttle.c.key_digest == key.digest,
    )

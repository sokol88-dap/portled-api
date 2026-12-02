"""Queries on users. Only this module calls the ``portled.auth_*`` definer
functions (docs/data-model.md#security-definer-functions)."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sqlalchemy import func, insert, text, update
from sqlalchemy.orm import Session

from src.auth.tables import users
from src.common.ids import OwnerId


class UserStatus(StrEnum):
    ACTIVE = "active"
    DISABLED = "disabled"


@dataclass(frozen=True, slots=True)
class NewUser:
    id: OwnerId
    login: str
    login_normalized: str
    password_hash: str


@dataclass(frozen=True, slots=True)
class UserSummary:
    """A user as ``users list`` shows it. It never carries the password hash."""

    login: str
    status: UserStatus
    created_at: datetime
    disabled_at: datetime | None


# Called by schema-qualified name: the runtime roles have no search_path.
_FIND_LOGIN = text("SELECT user_id FROM portled.auth_find_login(:login_normalized)")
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

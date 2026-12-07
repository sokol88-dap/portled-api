"""Queries on the users table. Only this module calls the ``portled.auth_*``
definer functions (docs/data-model.md#security-definer-functions)."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sqlalchemy import func, insert, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.tables import users
from src.common.ids import OwnerId


class UserStatus(StrEnum):
    ACTIVE = "active"
    DISABLED = "disabled"


@dataclass(frozen=True, slots=True)
class KnownUser:
    """The local user of an identity, as a request needs it."""

    user_id: OwnerId
    status: UserStatus


@dataclass(frozen=True, slots=True)
class UserSummary:
    """A user as ``users list`` shows it. A user from before revision 0006 that
    no one has linked yet has no identity, only its old login."""

    user_id: OwnerId
    identity_issuer: str | None
    identity_subject: str | None
    legacy_login: str | None
    status: UserStatus
    created_at: datetime
    disabled_at: datetime | None


# Called by schema-qualified name: the runtime roles have no search_path.
_FIND_IDENTITY = text(
    "SELECT user_id, status FROM portled.auth_find_identity(:issuer, :subject)"
)
_LIST_USERS = text(
    "SELECT user_id, identity_issuer, identity_subject, legacy_login, status,"
    " created_at, disabled_at FROM portled.auth_list_users()"
)


async def find_user(
    session: AsyncSession, issuer: str, subject: str
) -> KnownUser | None:
    """The user whose identity is exactly ``(issuer, subject)``, in any owner
    context."""
    row = (
        await session.execute(_FIND_IDENTITY, {"issuer": issuer, "subject": subject})
    ).one_or_none()
    if row is None:
        return None
    return KnownUser(OwnerId(row.user_id), UserStatus(row.status))


async def insert_user(
    session: AsyncSession, user_id: OwnerId, issuer: str, subject: str
) -> None:
    """Insert an active user for the identity. The session must be in the new
    user's own owner context, because the row policy compares ``id``."""
    await session.execute(
        insert(users).values(
            id=user_id, identity_issuer=issuer, identity_subject=subject
        )
    )


async def disable_user(session: AsyncSession) -> None:
    """Disable the session owner's user. A user already disabled keeps the time it
    was first disabled."""
    await session.execute(
        update(users)
        .where(users.c.status == UserStatus.ACTIVE)
        .values(status=UserStatus.DISABLED, disabled_at=func.now())
    )


async def set_identity(session: AsyncSession, issuer: str, subject: str) -> bool:
    """Make ``(issuer, subject)`` the identity of the session owner's user, and
    say whether the user exists."""
    linked = (
        await session.execute(
            update(users)
            .values(identity_issuer=issuer, identity_subject=subject)
            .returning(users.c.id)
        )
    ).one_or_none()
    return linked is not None


async def list_users(session: AsyncSession) -> list[UserSummary]:
    """Every user, oldest first, in any owner context."""
    return [
        UserSummary(
            user_id=OwnerId(row.user_id),
            identity_issuer=row.identity_issuer,
            identity_subject=row.identity_subject,
            legacy_login=row.legacy_login,
            status=UserStatus(row.status),
            created_at=row.created_at,
            disabled_at=row.disabled_at,
        )
        for row in await session.execute(_LIST_USERS)
    ]

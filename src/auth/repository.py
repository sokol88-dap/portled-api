"""Queries on the users table; the only caller of the ``auth_*`` definer functions."""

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
    user_id: OwnerId
    status: UserStatus


@dataclass(frozen=True, slots=True)
class UserSummary:
    """A user from before revision 0006 not linked yet has only a legacy login."""

    user_id: OwnerId
    identity_issuer: str | None
    identity_subject: str | None
    legacy_login: str | None
    status: UserStatus
    created_at: datetime
    disabled_at: datetime | None


# Schema-qualified: the runtime roles have no search_path.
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
    row = (
        await session.execute(_FIND_IDENTITY, {"issuer": issuer, "subject": subject})
    ).one_or_none()
    if row is None:
        return None
    return KnownUser(OwnerId(row.user_id), UserStatus(row.status))


async def insert_user(
    session: AsyncSession, user_id: OwnerId, issuer: str, subject: str
) -> None:
    """Run in the new user's own owner context: the row policy compares ``id``."""
    await session.execute(
        insert(users).values(
            id=user_id, identity_issuer=issuer, identity_subject=subject
        )
    )


async def disable_user(session: AsyncSession) -> None:
    await session.execute(
        update(users)
        .where(users.c.status == UserStatus.ACTIVE)
        .values(status=UserStatus.DISABLED, disabled_at=func.now())
    )


async def set_identity(session: AsyncSession, issuer: str, subject: str) -> bool:
    """Return whether the session owner's user exists."""
    linked = (
        await session.execute(
            update(users)
            .values(identity_issuer=issuer, identity_subject=subject)
            .returning(users.c.id)
        )
    ).one_or_none()
    return linked is not None


async def list_users(session: AsyncSession) -> list[UserSummary]:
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

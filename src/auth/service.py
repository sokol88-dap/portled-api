"""Local users: provisioning on first use and the administrator's commands."""

import logging
from uuid import UUID

from sqlalchemy.exc import IntegrityError, ProgrammingError

from src.auth import repository
from src.auth.identity import AuthenticatedIdentity, is_valid_subject
from src.auth.repository import KnownUser, UserStatus, UserSummary
from src.catalog import repository as catalog_repository
from src.catalog.core.settings import OwnerSettings
from src.common.ids import OwnerId, new_id
from src.db.errors import (
    INSUFFICIENT_PRIVILEGE,
    UNIQUE_VIOLATION,
    sqlstate,
    violated_constraint,
)
from src.db.uow import UnitOfWork

logger = logging.getLogger(__name__)

_IDENTITY_TAKEN = "uq_users_identity_issuer_identity_subject"


class AccountDisabled(Exception):
    """The identity's local user is disabled."""


class UserAdministrationError(Exception):
    """A user command that cannot be carried out. The message is safe to print."""


class UnknownSubject(UserAdministrationError):
    def __init__(self, subject: str) -> None:
        super().__init__(f"no user has the identity {subject}.")


class InvalidSubject(UserAdministrationError):
    def __init__(self, subject: str) -> None:
        super().__init__(
            f"{subject!r} is not a valid subject: it has 1 to 255 printable characters."
        )


class UnknownUser(UserAdministrationError):
    def __init__(self, user_id: UUID) -> None:
        super().__init__(f"no user has the ID {user_id}.")


class IdentityTaken(UserAdministrationError):
    def __init__(self, subject: str) -> None:
        super().__init__(f"the identity {subject} belongs to another user.")


class ListingNotAllowed(UserAdministrationError):
    def __init__(self) -> None:
        super().__init__(
            "only portled_migrator may list users. Run users list in the migrate"
            " service."
        )


async def user_for(uow: UnitOfWork, identity: AuthenticatedIdentity) -> OwnerId:
    """The identity's user, provisioned on first use. Access is already checked."""
    async with uow.system_transaction() as session:
        found = await repository.find_user(session, identity.issuer, identity.subject)
    if found is None:
        found = await _provision(uow, identity)
    if found.status != UserStatus.ACTIVE:
        raise AccountDisabled()
    return found.user_id


async def _provision(uow: UnitOfWork, identity: AuthenticatedIdentity) -> KnownUser:
    """Create the user and its settings in the new user's own owner context.

    Two first requests can race: the unique identity index sees rows the policy
    hides, so the loser's insert fails and it takes the winner's user.
    """
    user_id = OwnerId(new_id())
    try:
        async with uow.owner_transaction(user_id) as session:
            await repository.insert_user(
                session, user_id, identity.issuer, identity.subject
            )
            await catalog_repository.insert_owner_settings(
                session, user_id, OwnerSettings()
            )
    except IntegrityError as error:
        if not _violates(error, _IDENTITY_TAKEN):
            raise
        async with uow.system_transaction() as session:
            found = await repository.find_user(
                session, identity.issuer, identity.subject
            )
        if found is None:
            raise
        return found
    logger.info("auth.user_provisioned", extra={"owner_id": str(user_id)})
    return KnownUser(user_id, UserStatus.ACTIVE)


async def disable_user(uow: UnitOfWork, issuer: str, subject: str) -> None:
    async with uow.system_transaction() as session:
        found = await repository.find_user(session, issuer, subject)
    if found is None:
        raise UnknownSubject(subject)
    async with uow.owner_transaction(found.user_id) as session:
        await repository.disable_user(session)


async def link_identity(
    uow: UnitOfWork, user_id: UUID, issuer: str, subject: str
) -> None:
    if not is_valid_subject(subject):
        raise InvalidSubject(subject)
    try:
        async with uow.owner_transaction(OwnerId(user_id)) as session:
            if not await repository.set_identity(session, issuer, subject):
                raise UnknownUser(user_id)
    except IntegrityError as error:
        if _violates(error, _IDENTITY_TAKEN):
            raise IdentityTaken(subject) from None
        raise


async def list_users(uow: UnitOfWork) -> list[UserSummary]:
    """Only ``portled_migrator`` may list users (ADR-0015)."""
    try:
        async with uow.system_transaction() as session:
            return await repository.list_users(session)
    except ProgrammingError as error:
        if sqlstate(error) == INSUFFICIENT_PRIVILEGE:
            raise ListingNotAllowed() from None
        raise


def _violates(error: IntegrityError, constraint: str) -> bool:
    return (
        sqlstate(error) == UNIQUE_VIOLATION and violated_constraint(error) == constraint
    )

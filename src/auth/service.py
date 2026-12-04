"""Local users: the user of an identity, provisioned on first use, and the
administrator's commands (docs/security.md#local-users)."""

import logging
from uuid import UUID

from psycopg.errors import InsufficientPrivilege, UniqueViolation
from sqlalchemy.exc import IntegrityError, ProgrammingError

from src.auth import repository
from src.auth.identity import AuthenticatedIdentity, is_valid_subject
from src.auth.repository import KnownUser, UserStatus, UserSummary
from src.catalog import repository as catalog_repository
from src.catalog.core.settings import OwnerSettings
from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork

logger = logging.getLogger(__name__)

# Named by the naming convention in db/base.py.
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


def user_for(uow: UnitOfWork, identity: AuthenticatedIdentity) -> OwnerId:
    """The local user of ``identity``, made with the default owner settings the
    first time the identity uses Portled (docs/security.md#local-users).

    The caller has already checked that the identity may use Portled. Raise
    ``AccountDisabled`` if its user is disabled.
    """
    with uow.system_transaction() as session:
        found = repository.find_user(session, identity.issuer, identity.subject)
    if found is None:
        found = _provision(uow, identity)
    if found.status != UserStatus.ACTIVE:
        raise AccountDisabled()
    return found.user_id


def _provision(uow: UnitOfWork, identity: AuthenticatedIdentity) -> KnownUser:
    """Create the user and its settings in one transaction, in the new user's own
    owner context.

    Two first requests of one identity can race. The unique index on the
    identity sees every row, including those the row policy hides, so the
    second insert fails and that request uses the first one's user.
    """
    user_id = OwnerId(new_id())
    try:
        with uow.owner_transaction(user_id) as session:
            repository.insert_user(session, user_id, identity.issuer, identity.subject)
            catalog_repository.insert_owner_settings(session, user_id, OwnerSettings())
    except IntegrityError as error:
        if not _violates(error, _IDENTITY_TAKEN):
            raise
        with uow.system_transaction() as session:
            found = repository.find_user(session, identity.issuer, identity.subject)
        if found is None:
            raise
        return found
    logger.info("auth.user_provisioned", extra={"owner_id": str(user_id)})
    return KnownUser(user_id, UserStatus.ACTIVE)


def disable_user(uow: UnitOfWork, issuer: str, subject: str) -> None:
    """Disable the user of the identity ``(issuer, subject)``, which ends its
    access at its next request. Disabling a disabled user changes nothing."""
    with uow.system_transaction() as session:
        found = repository.find_user(session, issuer, subject)
    if found is None:
        raise UnknownSubject(subject)
    with uow.owner_transaction(found.user_id) as session:
        repository.disable_user(session)


def link_identity(uow: UnitOfWork, user_id: UUID, issuer: str, subject: str) -> None:
    """Make ``(issuer, subject)`` the identity of the existing user ``user_id``,
    whose data it then reaches (docs/operations.md#linking-an-identity).

    That is how a user from before revision 0006 gets an identity, and how a user
    whose identity was deleted from the provider gets a new one. A subject that
    no token could carry, such as an empty one, is refused before anything
    changes, so the user keeps the identity it has.
    """
    if not is_valid_subject(subject):
        raise InvalidSubject(subject)
    try:
        with uow.owner_transaction(OwnerId(user_id)) as session:
            if not repository.set_identity(session, issuer, subject):
                raise UnknownUser(user_id)
    except IntegrityError as error:
        if _violates(error, _IDENTITY_TAKEN):
            raise IdentityTaken(subject) from None
        raise


def list_users(uow: UnitOfWork) -> list[UserSummary]:
    """Every user, oldest first.

    Only ``portled_migrator`` may list users: the API never needs to
    (docs/decisions/0015-user-administration-lookups.md).
    """
    try:
        with uow.system_transaction() as session:
            return repository.list_users(session)
    except ProgrammingError as error:
        if isinstance(error.orig, InsufficientPrivilege):
            raise ListingNotAllowed() from None
        raise


def _violates(error: IntegrityError, constraint: str) -> bool:
    cause = error.orig
    return (
        isinstance(cause, UniqueViolation) and cause.diag.constraint_name == constraint
    )

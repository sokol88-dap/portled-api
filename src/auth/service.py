"""Provisioning users: create, disable and list them (docs/security.md#passwords)."""

import re
import unicodedata
from collections.abc import Sequence

from psycopg.errors import InsufficientPrivilege, UniqueViolation
from sqlalchemy.exc import IntegrityError, ProgrammingError

from src.auth import repository
from src.auth.passwords import hash_password
from src.auth.repository import NewUser, UserSummary
from src.catalog import repository as catalog_repository
from src.catalog.core.settings import OwnerSettings
from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork

_LOGIN_PATTERN = re.compile(r"[a-z0-9._-]{3,64}")
# The longest password the sign-in form takes in full (docs/security.md#passwords).
MAX_PASSWORD_LENGTH = 1024
# Named by the naming convention in db/base.py.
_LOGIN_TAKEN = "uq_users_login_normalized"


class UserAdministrationError(Exception):
    """A user command that cannot be carried out. The message is safe to print:
    it never holds a password."""


class InvalidLogin(UserAdministrationError):
    def __init__(self, login: str) -> None:
        super().__init__(
            f"{login!r} is not a valid login. After normalisation a login has 3 to 64"
            " characters from a-z, 0-9, '.', '_' and '-'."
        )


class EmptyPassword(UserAdministrationError):
    def __init__(self) -> None:
        super().__init__("the password must not be empty.")


class PasswordTooLong(UserAdministrationError):
    def __init__(self) -> None:
        super().__init__(
            f"the password must not be longer than {MAX_PASSWORD_LENGTH} characters."
        )


class LoginTaken(UserAdministrationError):
    def __init__(self, login_normalized: str) -> None:
        super().__init__(f"the login {login_normalized} is taken.")


class UnknownLogin(UserAdministrationError):
    def __init__(self, login_normalized: str) -> None:
        super().__init__(f"no user has the login {login_normalized}.")


class ListingNotAllowed(UserAdministrationError):
    def __init__(self) -> None:
        super().__init__(
            "only portled_migrator may list users. Run users list in the migrate"
            " service."
        )


class UnknownCodes(UserAdministrationError):
    def __init__(self, codes: Sequence[str]) -> None:
        super().__init__(
            "not in the ISO 4217 currency or ISO 3166-1 country list:"
            f" {', '.join(codes)}."
        )


def normalize_login(login: str) -> str:
    """Return the form of ``login`` that sign-in matches: NFKC, then case folding,
    then trimming. Raise ``InvalidLogin`` unless it matches ``[a-z0-9._-]{3,64}``."""
    normalized = unicodedata.normalize("NFKC", login).casefold().strip()
    if _LOGIN_PATTERN.fullmatch(normalized) is None:
        raise InvalidLogin(login)
    return normalized


def create_user(
    uow: UnitOfWork, login: str, password: str, settings: OwnerSettings
) -> OwnerId:
    """Create an active user with an Argon2id hash of ``password`` and the owner
    ``settings``, and return its ID.

    The login is kept as given, without surrounding whitespace, next to its
    normalised form. A normalised login that another user has is rejected.
    """
    login_normalized = normalize_login(login)
    if not password:
        raise EmptyPassword()
    if len(password) > MAX_PASSWORD_LENGTH:
        raise PasswordTooLong()
    user = NewUser(
        id=OwnerId(new_id()),
        login=login.strip(),
        login_normalized=login_normalized,
        password_hash=hash_password(password),
    )
    _insert(uow, user, settings)
    return user.id


def _insert(uow: UnitOfWork, user: NewUser, settings: OwnerSettings) -> None:
    """Write both rows in the new user's own owner context: the ``users`` row
    policy lets a transaction write only its owner's row."""
    try:
        with uow.owner_transaction(user.id) as session:
            if codes := catalog_repository.missing_codes(session, settings):
                raise UnknownCodes(codes)
            repository.insert_user(session, user)
            catalog_repository.insert_owner_settings(session, user.id, settings)
    except IntegrityError as error:
        # The unique index sees every owner's rows, including those the row
        # policy hides, so a duplicate is caught without looking it up first.
        cause = error.orig
        if (
            isinstance(cause, UniqueViolation)
            and cause.diag.constraint_name == _LOGIN_TAKEN
        ):
            raise LoginTaken(user.login_normalized) from None
        raise


def disable_user(uow: UnitOfWork, login: str) -> None:
    """Disable the user whose normalised login matches ``login``. Disabling a
    disabled user changes nothing."""
    login_normalized = normalize_login(login)
    with uow.system_transaction() as session:
        owner = repository.find_user_id(session, login_normalized)
    if owner is None:
        raise UnknownLogin(login_normalized)
    with uow.owner_transaction(owner) as session:
        repository.disable_user(session)


def list_users(uow: UnitOfWork) -> list[UserSummary]:
    """Every user, ordered by normalised login.

    Only ``portled_migrator`` may list users: ``portled_api`` can read the password
    hash of any login it names (docs/decisions/0015-user-administration-lookups.md).
    """
    try:
        with uow.system_transaction() as session:
            return repository.list_users(session)
    except ProgrammingError as error:
        if isinstance(error.orig, InsufficientPrivilege):
            raise ListingNotAllowed() from None
        raise

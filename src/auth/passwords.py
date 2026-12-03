"""Password hashing with Argon2id (docs/security.md#passwords)."""

import secrets

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

# The library's maintained defaults (RFC 9106, low memory), so an upgrade of
# argon2-cffi can raise them without a code change here.
_HASHER = PasswordHasher()
# Checked instead of a hash when the login is unknown, so an unknown login takes
# as long as a wrong password. Made with the same parameters as real hashes, of
# a password nobody knows.
_DUMMY_HASH = _HASHER.hash(secrets.token_urlsafe())


def hash_password(password: str) -> str:
    """Return the Argon2id hash of ``password``, with a new random salt."""
    return _HASHER.hash(password)


def password_matches(password_hash: str | None, password: str) -> bool:
    """Whether ``password`` matches ``password_hash``. With no hash, as for an
    unknown login, it is checked against a dummy hash and never matches."""
    try:
        _HASHER.verify(password_hash or _DUMMY_HASH, password)
    except VerifyMismatchError:
        return False
    return password_hash is not None


def needs_rehash(password_hash: str) -> bool:
    """Whether ``password_hash`` was made with parameters older than the current ones."""
    return _HASHER.check_needs_rehash(password_hash)

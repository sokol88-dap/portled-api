"""Password hashing with Argon2id (docs/security.md#passwords)."""

from argon2 import PasswordHasher

# The library's maintained defaults (RFC 9106, low memory), so an upgrade of
# argon2-cffi can raise them without a code change here.
_HASHER = PasswordHasher()


def hash_password(password: str) -> str:
    """Return the Argon2id hash of ``password``, with a new random salt."""
    return _HASHER.hash(password)

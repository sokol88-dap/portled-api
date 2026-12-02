"""Password hashing with Argon2id (docs/security.md#passwords)."""

from argon2 import PasswordHasher, extract_parameters
from argon2.profiles import get_default_parameters

from src.auth.passwords import hash_password

PASSWORD = "correct horse battery staple"


def test_the_hash_verifies_the_password() -> None:
    assert PasswordHasher().verify(hash_password(PASSWORD), PASSWORD)


def test_the_hash_uses_argon2id_with_the_librarys_defaults() -> None:
    assert extract_parameters(hash_password(PASSWORD)) == get_default_parameters()


def test_each_hash_has_its_own_salt() -> None:
    assert hash_password(PASSWORD) != hash_password(PASSWORD)

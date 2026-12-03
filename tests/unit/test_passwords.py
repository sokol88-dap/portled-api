"""Password hashing with Argon2id (docs/security.md#passwords)."""

import pytest
from argon2 import PasswordHasher, extract_parameters
from argon2.profiles import get_default_parameters

from src.auth.passwords import hash_password, needs_rehash, password_matches

PASSWORD = "correct horse battery staple"


def test_the_hash_verifies_the_password() -> None:
    assert PasswordHasher().verify(hash_password(PASSWORD), PASSWORD)


def test_the_hash_uses_argon2id_with_the_librarys_defaults() -> None:
    assert extract_parameters(hash_password(PASSWORD)) == get_default_parameters()


def test_each_hash_has_its_own_salt() -> None:
    assert hash_password(PASSWORD) != hash_password(PASSWORD)


def test_the_right_password_matches() -> None:
    assert password_matches(hash_password(PASSWORD), PASSWORD)


def test_a_wrong_password_does_not_match() -> None:
    assert not password_matches(hash_password(PASSWORD), "Tr0ub4dor&3")


def test_an_unknown_user_is_checked_against_the_dummy_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unknown login costs one Argon2id verification, as a wrong password does,
    so the time taken doesn't tell whether the user exists
    (docs/security.md#passwords)."""
    verified: list[str] = []
    verify = PasswordHasher.verify

    def recording_verify(hasher: PasswordHasher, hash: str, password: str) -> bool:
        verified.append(hash)
        return verify(hasher, hash, password)

    monkeypatch.setattr(PasswordHasher, "verify", recording_verify)

    matches = password_matches(None, PASSWORD)

    assert not matches
    [dummy_hash] = verified
    assert extract_parameters(dummy_hash) == get_default_parameters()


def test_a_hash_with_weaker_parameters_needs_a_rehash() -> None:
    weak = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)

    assert needs_rehash(weak.hash(PASSWORD))
    assert not needs_rehash(hash_password(PASSWORD))

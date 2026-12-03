"""Stateless HMAC CSRF tokens (docs/decisions/0009-hmac-csrf-tokens.md)."""

from uuid import UUID

import pytest

from src.auth import csrf

KEY = b"a test key that is long enough to be a real one"
OTHER_KEY = b"another test key, just as long as the first one"
PRESESSION = "Mx9k2Q"
SESSION_ID = UUID("01938a52-0000-7000-8000-000000000001")


def test_a_login_token_is_bound_to_its_pre_session() -> None:
    token = csrf.login_token(KEY, PRESESSION)

    assert csrf.matches(csrf.login_token(KEY, PRESESSION), token)
    assert not csrf.matches(csrf.login_token(KEY, "another"), token)


def test_a_session_token_is_bound_to_its_session() -> None:
    token = csrf.session_token(KEY, SESSION_ID)

    assert csrf.matches(csrf.session_token(KEY, SESSION_ID), token)
    assert not csrf.matches(
        csrf.session_token(KEY, UUID("01938a52-0000-7000-8000-000000000002")), token
    )


def test_a_login_token_never_passes_as_a_session_token() -> None:
    # Different labels keep the two kinds apart even for the same input.
    assert csrf.login_token(KEY, str(SESSION_ID)) != csrf.session_token(KEY, SESSION_ID)


def test_a_token_made_with_another_key_does_not_match() -> None:
    assert not csrf.matches(
        csrf.session_token(KEY, SESSION_ID), csrf.session_token(OTHER_KEY, SESSION_ID)
    )


@pytest.mark.parametrize("submitted", [None, ""], ids=["missing", "empty"])
def test_a_missing_token_does_not_match(submitted: str | None) -> None:
    assert not csrf.matches(csrf.login_token(KEY, PRESESSION), submitted)

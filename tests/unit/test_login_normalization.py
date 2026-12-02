"""Login normalisation (docs/security.md#passwords)."""

import pytest

from src.auth.service import InvalidLogin, normalize_login


@pytest.mark.parametrize(
    "login, normalized",
    [
        ("alice", "alice"),
        ("Alice", "alice"),
        (" \talice \n", "alice"),
        ("ＡＬＩＣＥ", "alice"),
        ("Kate", "kate"),
        ("Straße", "strasse"),
        ("a.b_c-9", "a.b_c-9"),
        ("abc", "abc"),
        ("a" * 64, "a" * 64),
    ],
    ids=[
        "lowercase",
        "uppercase",
        "surrounding-whitespace",
        "fullwidth",
        "kelvin-sign",
        "sharp-s",
        "dot-underscore-hyphen-digit",
        "shortest",
        "longest",
    ],
)
def test_a_login_is_normalized(login: str, normalized: str) -> None:
    assert normalize_login(login) == normalized


@pytest.mark.parametrize(
    "login",
    ["ab", "a" * 65, "al ice", "alice@home", "élise", "", "   "],
    ids=[
        "too-short",
        "too-long",
        "inner-space",
        "at-sign",
        "non-ascii-letter",
        "empty",
        "only-whitespace",
    ],
)
def test_a_login_outside_the_pattern_is_rejected(login: str) -> None:
    with pytest.raises(InvalidLogin):
        normalize_login(login)

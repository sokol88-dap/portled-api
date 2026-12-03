"""Whether a counted sign-in attempt may go ahead
(docs/security.md#rate-limiting, docs/decisions/0008-db-backed-login-throttle.md).

The count includes the attempt being decided, and its window is the current
one: the database starts a new window when the old one has ended.
"""

import base64
from datetime import UTC, datetime, timedelta

import pytest

from src.auth import csrf
from src.auth.rate_limit import retry_after, throttle_digest
from src.auth.repository import FailureCount, ThrottleScope

WINDOW_START = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
WINDOW = timedelta(minutes=15)
LIMIT = 5


def retry_after_at(attempts: int, elapsed: timedelta) -> int | None:
    return retry_after(
        FailureCount(WINDOW_START, attempts), LIMIT, WINDOW, WINDOW_START + elapsed
    )


@pytest.mark.parametrize("attempts", [1, LIMIT], ids=["first", "last-allowed"])
def test_attempts_up_to_the_limit_go_ahead(attempts: int) -> None:
    assert retry_after_at(attempts, timedelta(0)) is None


@pytest.mark.parametrize("attempts", [LIMIT + 1, LIMIT + 7], ids=["next", "later"])
def test_an_attempt_past_the_limit_waits_until_the_window_ends(attempts: int) -> None:
    assert retry_after_at(attempts, timedelta(minutes=10)) == 300


def test_the_wait_is_rounded_up_to_whole_seconds() -> None:
    assert retry_after_at(LIMIT + 1, timedelta(minutes=10, microseconds=1)) == 300


def test_a_throttle_digest_is_never_a_sign_in_form_token() -> None:
    # The sign-in page derives a token from any pre-session the browser sends.
    # Were the two digests the same, it would reveal the stored digest of any
    # login.
    key = b"a test key that is long enough to be a real one"
    form_token = csrf.login_token(key, "alice")

    digest = throttle_digest(key, ThrottleScope.LOGIN, "alice")

    assert digest != base64.urlsafe_b64decode(f"{form_token}=")

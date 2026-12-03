"""The sign-in throttle under parallel attempts and across windows, against real
PostgreSQL (docs/security.md#rate-limiting, docs/testing.md#concurrency-tests)."""

import secrets
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from src.auth.rate_limit import LoginThrottle, ThrottleLimits
from src.auth.tables import login_throttle
from src.common.clock import FixedClock
from src.db.uow import UnitOfWork

LIMITS = ThrottleLimits(per_login=5, per_ip=30, window=timedelta(minutes=15))
KEY = secrets.token_bytes(32)
START = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
PARALLEL_ATTEMPTS = 10


def random_login() -> str:
    return f"alice-{secrets.token_hex(4)}"


def random_address() -> str:
    """An address from the documentation range, 2001:db8::/32."""
    return f"2001:db8::{secrets.token_hex(2)}:{secrets.token_hex(2)}"


def waits_in_parallel(
    throttle: LoginThrottle, login: str, address: str
) -> list[int | None]:
    """The waits of ``PARALLEL_ATTEMPTS`` attempts released at once. An attempt
    that raises fails the test instead of going uncounted."""
    barrier = threading.Barrier(PARALLEL_ATTEMPTS)

    def attempt() -> int | None:
        barrier.wait()
        return throttle.admit(login, address).retry_after

    with ThreadPoolExecutor(PARALLEL_ATTEMPTS) as pool:
        attempts = [pool.submit(attempt) for _ in range(PARALLEL_ATTEMPTS)]
        return [future.result() for future in attempts]


def test_parallel_attempts_never_pass_the_limit_together(api_uow: UnitOfWork) -> None:
    throttle = LoginThrottle(api_uow, FixedClock(START), LIMITS, KEY)
    outcomes: list[Counter[int | None]] = []
    for _ in range(20):
        login, address = random_login(), random_address()
        for _ in range(LIMITS.per_login - 1):
            throttle.admit(login, address)

        outcomes.append(Counter(waits_in_parallel(throttle, login, address)))

    # One goes ahead, and every other one is told to wait out the window.
    assert outcomes == [Counter({None: 1, 900: PARALLEL_ATTEMPTS - 1})] * 20


def test_a_success_is_taken_back_only_from_the_window_that_counted_it(
    api_uow: UnitOfWork,
) -> None:
    clock = FixedClock(START)
    limits = ThrottleLimits(per_login=5, per_ip=2, window=timedelta(minutes=15))
    throttle = LoginThrottle(api_uow, clock, limits, KEY)
    address = random_address()
    admitted = throttle.admit(random_login(), address)
    # The sign-in is still checking its password when the window ends, and
    # another attempt starts the address's next window.
    clock.advance(limits.window)
    throttle.admit(random_login(), address)

    throttle.forgive(random_login(), admitted)
    waits = [throttle.admit(random_login(), address).retry_after for _ in range(2)]

    assert waits == [None, 900]


def test_an_attempt_refused_for_its_address_is_never_counted(
    api_uow: UnitOfWork,
) -> None:
    limits = ThrottleLimits(per_login=5, per_ip=1, window=timedelta(minutes=15))
    throttle = LoginThrottle(api_uow, FixedClock(START), limits, KEY)
    address = random_address()
    signing_in = throttle.admit(random_login(), address)
    # A second sign-in from the same address while the first checks its password.
    overlapping = throttle.admit(random_login(), address)
    throttle.forgive(random_login(), signing_in)

    later = throttle.admit(random_login(), address)

    waits = (signing_in.retry_after, overlapping.retry_after, later.retry_after)
    assert waits == (None, 900, None)


def test_an_attempt_refused_for_its_login_is_never_counted_for_its_address(
    api_uow: UnitOfWork,
) -> None:
    limits = ThrottleLimits(per_login=1, per_ip=1, window=timedelta(minutes=15))
    throttle = LoginThrottle(api_uow, FixedClock(START), limits, KEY)
    login, address = random_login(), random_address()
    throttle.admit(login, random_address())
    refused = throttle.admit(login, address)

    other_login = throttle.admit(random_login(), address)

    assert (refused.retry_after, other_login.retry_after) == (900, None)


def test_rows_of_ended_windows_are_deleted(api_uow: UnitOfWork) -> None:
    # Older than every other test's rows, so it is among the first deleted.
    clock = FixedClock(datetime(2020, 1, 1, tzinfo=UTC))
    throttle = LoginThrottle(api_uow, clock, LIMITS, KEY)
    throttle.admit(random_login(), random_address())
    clock.advance(LIMITS.window)

    throttle.admit(random_login(), random_address())

    with api_uow.system_transaction() as session:
        left = session.scalar(
            select(func.count()).where(
                login_throttle.c.window_started_at == datetime(2020, 1, 1, tzinfo=UTC)
            )
        )
    assert left == 0

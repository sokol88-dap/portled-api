"""The clock (docs/architecture.md#extension-points)."""

from datetime import UTC, datetime, timedelta

import pytest

from src.common.clock import FixedClock, SystemClock

START = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def test_the_system_clock_tells_the_current_utc_time() -> None:
    before = datetime.now(UTC)

    now = SystemClock().now()

    assert now.tzinfo is UTC
    assert before <= now <= datetime.now(UTC)


def test_a_fixed_clock_stands_still() -> None:
    clock = FixedClock(START)

    assert [clock.now(), clock.now()] == [START, START]


def test_a_fixed_clock_moves_only_when_advanced() -> None:
    clock = FixedClock(START)

    clock.advance(timedelta(minutes=15))

    assert clock.now() == START + timedelta(minutes=15)


def test_a_fixed_clock_refuses_a_naive_time() -> None:
    with pytest.raises(ValueError, match="time zone"):
        FixedClock(datetime(2026, 12, 1, 9, 0))

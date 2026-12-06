"""Which version of a deposit's terms is in effect on a date, and when the terms
mature (docs/data-model.md#catalog)."""

from datetime import date
from decimal import Decimal

import pytest

from src.catalog.core.deposit_terms import (
    DepositTerms,
    matures_between,
    terms_in_effect,
)

OPENING = DepositTerms(
    effective_on=date(2026, 10, 2),
    rate=Decimal("4.00"),
    rate_unit="percent_per_year",
    maturity_on=date(2027, 10, 2),
)
RENEWAL = DepositTerms(
    effective_on=date(2027, 10, 2),
    rate=Decimal("3.50"),
    rate_unit="percent_per_year",
    maturity_on=date(2028, 10, 2),
)


@pytest.mark.parametrize(
    ("on", "expected"),
    [
        (date(2026, 10, 1), None),
        (date(2026, 10, 2), OPENING),
        (date(2027, 10, 1), OPENING),
        (date(2027, 10, 2), RENEWAL),
        (date(2030, 1, 1), RENEWAL),
    ],
    ids=[
        "day-before-the-first",
        "first-effective-date",
        "day-before-the-second",
        "second-effective-date",
        "long-after",
    ],
)
def test_the_terms_in_effect_are_the_latest_version_effective_on_or_before_the_date(
    on: date, expected: DepositTerms | None
) -> None:
    assert terms_in_effect([OPENING, RENEWAL], on) == expected


def test_the_versions_may_come_in_any_order() -> None:
    assert terms_in_effect([RENEWAL, OPENING], date(2027, 1, 1)) == OPENING


def test_an_account_without_terms_has_none_in_effect() -> None:
    assert terms_in_effect([], date(2027, 1, 1)) is None


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        (date(2027, 10, 2), date(2027, 10, 2), True),
        (date(2027, 10, 3), None, False),
        (None, date(2027, 10, 1), False),
        (date(2027, 1, 1), None, True),
        (None, date(2027, 12, 31), True),
        (None, None, True),
    ],
    ids=[
        "on-both-bounds",
        "after-the-start",
        "before-the-end",
        "open-end",
        "open-start",
        "no-bounds",
    ],
)
def test_terms_mature_between_bounds_that_both_count(
    start: date | None, end: date | None, expected: bool
) -> None:
    assert matures_between(OPENING, start, end) is expected


def test_terms_without_a_maturity_never_mature() -> None:
    open_ended = DepositTerms(
        effective_on=date(2026, 10, 2),
        rate=Decimal("1.5"),
        rate_unit="percent_per_year",
    )

    assert not matures_between(open_ended, None, None)


def test_an_account_without_terms_never_matures() -> None:
    assert not matures_between(None, None, None)

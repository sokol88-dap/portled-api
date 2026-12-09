"""Where a correction's re-check starts (docs/accounting.md#corrections)."""

from datetime import date
from decimal import Decimal

import pytest

from src.common.ids import new_id
from src.ledger.core.commands import CashIn
from src.ledger.core.corrections import earliest_changed_date
from src.ledger.core.movements import Movement
from src.ledger.core.posting import plan_cash_in

ACCOUNT = new_id()
GEL = new_id()


def credit(booked_on: date) -> Movement:
    [movement] = plan_cash_in(CashIn(ACCOUNT, GEL, Decimal(20), booked_on)).movements
    return movement


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ([credit(date(2026, 6, 10))], [credit(date(2026, 6, 20))], date(2026, 6, 10)),
        ([credit(date(2026, 6, 10))], [credit(date(2026, 6, 1))], date(2026, 6, 1)),
        ([credit(date(2026, 6, 12)), credit(date(2026, 6, 10))], [], date(2026, 6, 10)),
    ],
    ids=["replaced-later", "replaced-earlier", "voided"],
)
def test_the_earliest_of_the_old_and_new_dates(
    old: list[Movement], new: list[Movement], expected: date
) -> None:
    assert earliest_changed_date(old, new) == expected


def test_voiding_a_voided_operation_changes_no_date() -> None:
    assert earliest_changed_date([], []) is None

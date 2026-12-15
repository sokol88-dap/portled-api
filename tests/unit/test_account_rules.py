"""Account rules: institution changes, deposit terms and status."""

from datetime import date
from uuid import UUID

import pytest

from src.catalog.core.accounts import (
    closing_day_refusal,
    has_deposit_terms,
    may_record_institution,
    opening_day_refusal,
    status_on,
)
from src.common.errors import (
    CLOSED_BEFORE_OPENED,
    LEGS_AFTER_CLOSING,
    LEGS_BEFORE_OPENING,
    SNAPSHOTS_AFTER_CLOSING,
    SNAPSHOTS_BEFORE_OPENING,
)
from src.common.ids import new_id

PROVIDER = new_id()
OTHER = new_id()


@pytest.mark.parametrize(
    ("kind", "current", "new", "allowed"),
    [
        ("pension", None, PROVIDER, True),
        ("pension", PROVIDER, PROVIDER, True),
        ("pension", PROVIDER, OTHER, False),
        ("wallet", None, PROVIDER, False),
        ("bank", PROVIDER, OTHER, False),
        ("bank", PROVIDER, PROVIDER, True),
    ],
    ids=[
        "pension-provider-becomes-known",
        "pension-provider-sent-again",
        "pension-provider-replaced",
        "wallet-given-an-institution",
        "bank-moved",
        "bank-institution-sent-again",
    ],
)
def test_only_an_unknown_pension_provider_is_recorded_later(
    kind: str, current: UUID | None, new: UUID, allowed: bool
) -> None:
    assert may_record_institution(kind, current, new) is allowed


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("term_deposit", True),
        ("bank", False),
        ("wallet", False),
        ("exchange", False),
        ("brokerage", False),
        ("pension", False),
    ],
)
def test_only_a_term_deposit_has_deposit_terms(kind: str, expected: bool) -> None:
    assert has_deposit_terms(kind) is expected


@pytest.mark.parametrize(
    ("closed_on", "day", "status"),
    [
        (None, date(2026, 11, 30), "open"),
        (date(2026, 11, 30), date(2026, 11, 29), "open"),
        (date(2026, 11, 30), date(2026, 11, 30), "closed"),
        (date(2026, 11, 30), date(2027, 1, 1), "closed"),
    ],
    ids=["never-closed", "day-before-closing", "closing-day", "after-closing"],
)
def test_an_account_is_closed_from_its_closing_day_on(
    closed_on: date | None, day: date, status: str
) -> None:
    assert status_on(closed_on, day) == status


OCT_2 = date(2026, 10, 2)
OCT_4 = date(2026, 10, 4)
OCT_5 = date(2026, 10, 5)


@pytest.mark.parametrize(
    ("opened_on", "closed_on", "first_leg_on", "first_snapshot_on", "refusal"),
    [
        (OCT_2, None, None, None, None),
        (OCT_5, None, OCT_5, None, None),
        (OCT_5, None, OCT_2, None, LEGS_BEFORE_OPENING),
        (OCT_5, None, None, OCT_4, None),
        (OCT_5, None, None, OCT_2, SNAPSHOTS_BEFORE_OPENING),
        (OCT_5, OCT_5, None, None, None),
        (OCT_5, OCT_2, None, None, CLOSED_BEFORE_OPENED),
        (OCT_5, OCT_2, OCT_2, OCT_2, CLOSED_BEFORE_OPENED),
    ],
    ids=[
        "no-history",
        "on-the-first-leg",
        "after-a-leg",
        "the-day-after-the-first-snapshot",
        "after-a-snapshot",
        "on-the-closing-day",
        "after-the-closing-day",
        "after-all",
    ],
)
def test_an_account_opens_by_its_first_leg_snapshot_and_its_closing_day(
    opened_on: date,
    closed_on: date | None,
    first_leg_on: date | None,
    first_snapshot_on: date | None,
    refusal: str | None,
) -> None:
    assert (
        opening_day_refusal(opened_on, closed_on, first_leg_on, first_snapshot_on)
        == refusal
    )


@pytest.mark.parametrize(
    ("closed_on", "last_leg_on", "last_snapshot_on", "refusal"),
    [
        (OCT_5, None, None, None),
        (OCT_5, OCT_5, None, None),
        (OCT_4, OCT_5, None, LEGS_AFTER_CLOSING),
        (OCT_5, None, OCT_5, None),
        (OCT_4, None, OCT_5, SNAPSHOTS_AFTER_CLOSING),
        (OCT_2, OCT_5, OCT_4, LEGS_AFTER_CLOSING),
    ],
    ids=[
        "no-history",
        "on-the-last-leg",
        "before-a-leg",
        "on-the-last-snapshot",
        "before-a-snapshot",
        "before-both",
    ],
)
def test_an_account_closes_no_earlier_than_its_last_leg_and_snapshot(
    closed_on: date,
    last_leg_on: date | None,
    last_snapshot_on: date | None,
    refusal: str | None,
) -> None:
    """Nothing the account holds may fall after the day it closed
    (docs/accounting.md#closing-day)."""
    assert closing_day_refusal(closed_on, last_leg_on, last_snapshot_on) == refusal

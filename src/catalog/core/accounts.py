"""Rules about an owner's accounts (docs/api.md#catalog-and-settings)."""

from datetime import date
from typing import Final
from uuid import UUID

from src.common.errors import (
    CLOSED_BEFORE_OPENED,
    LEGS_AFTER_CLOSING,
    LEGS_BEFORE_OPENING,
    SNAPSHOTS_AFTER_CLOSING,
    SNAPSHOTS_BEFORE_OPENING,
)

KINDS_WITHOUT_INSTITUTION: Final = frozenset({"wallet", "pension"})


def may_record_institution(kind: str, current: UUID | None, new: UUID) -> bool:
    """Only a pension's unknown provider may be recorded later. Resending is allowed."""
    return new == current or (kind == "pension" and current is None)


def has_deposit_terms(kind: str) -> bool:
    """Only a term deposit (spec §3): terms would give another account a maturity."""
    return kind == "term_deposit"


def status_on(closed_on: date | None, day: date) -> str:
    """A business day is taken whole: an account is closed on its closing day."""
    return "open" if closed_on is None or day < closed_on else "closed"


def opening_day_refusal(
    opened_on: date,
    closed_on: date | None,
    first_leg_on: date | None,
    first_snapshot_on: date | None,
) -> str | None:
    """Why the account can't have opened on ``opened_on``, or None if it can.

    It can't open after it closed. Nor can it open after a leg already posted to
    it, which would then fall before the day it opened, or more than a day after a
    balance it was observed with: the end of the day before is its starting point
    (docs/accounting.md#opening-day).
    """
    if closed_on is not None and closed_on < opened_on:
        return CLOSED_BEFORE_OPENED
    if first_leg_on is not None and first_leg_on < opened_on:
        return LEGS_BEFORE_OPENING
    if first_snapshot_on is not None and (opened_on - first_snapshot_on).days > 1:
        return SNAPSHOTS_BEFORE_OPENING
    return None


def closing_day_refusal(
    closed_on: date, last_leg_on: date | None, last_snapshot_on: date | None
) -> str | None:
    """Why the account can't have closed on ``closed_on``, or None if it can.

    It can't close before a leg already posted to it, or a balance it was observed
    with, which would then fall after the day it closed: nothing happens at an
    account once it has closed (docs/accounting.md#closing-day). A closing before
    the opening day is the table's own CHECK to refuse.
    """
    if last_leg_on is not None and last_leg_on > closed_on:
        return LEGS_AFTER_CLOSING
    if last_snapshot_on is not None and last_snapshot_on > closed_on:
        return SNAPSHOTS_AFTER_CLOSING
    return None

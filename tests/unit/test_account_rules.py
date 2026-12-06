"""Which institution an account can be given after it is opened, which accounts
have deposit terms, and an account's status on a day
(docs/api.md#catalog-and-settings)."""

from datetime import date
from uuid import UUID

import pytest

from src.catalog.core.accounts import (
    has_deposit_terms,
    may_record_institution,
    status_on,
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

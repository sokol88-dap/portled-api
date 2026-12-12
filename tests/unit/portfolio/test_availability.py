"""Which part of a holding can be used (docs/accounting.md#availability)."""

from datetime import date
from decimal import Decimal

import pytest

from src.catalog.core.deposit_terms import DepositTerms
from src.ledger.core.movements import Bucket
from src.portfolio.core.availability import (
    Availability,
    Restriction,
    availability_breakdown,
    derived_restriction,
)

OPENED_ON = date(2026, 10, 2)
OCTOBER_31 = date(2026, 10, 31)
MATURES_ON = date(2027, 10, 2)


def terms(
    early_withdrawal: str | None,
    *,
    effective_on: date = OPENED_ON,
    maturity_on: date | None = MATURES_ON,
) -> DepositTerms:
    return DepositTerms(
        effective_on,
        Decimal(4),
        "percent_per_year",
        maturity_on=maturity_on,
        early_withdrawal=early_withdrawal,
    )


def test_every_unit_of_a_pension_account_is_pension_restricted() -> None:
    assert derived_restriction("pension", (), OCTOBER_31) == "pension"


@pytest.mark.parametrize("kind", ["bank", "wallet", "exchange", "brokerage"])
def test_other_kinds_of_account_have_no_derived_restriction(kind: str) -> None:
    assert derived_restriction(kind, (), OCTOBER_31) is None


def test_a_deposit_that_cannot_be_withdrawn_early_is_restricted_until_it_matures() -> (
    None
):
    locked = (terms("not_allowed"),)

    assert derived_restriction("term_deposit", locked, OPENED_ON) == "contractual"
    assert (
        derived_restriction("term_deposit", locked, date(2027, 10, 1)) == "contractual"
    )
    assert derived_restriction("term_deposit", locked, MATURES_ON) is None
    assert derived_restriction("term_deposit", locked, date(2027, 10, 3)) is None


def test_a_deposit_with_no_maturity_stated_stays_restricted() -> None:
    locked = (terms("not_allowed", maturity_on=None),)

    assert derived_restriction("term_deposit", locked, OCTOBER_31) == "contractual"


@pytest.mark.parametrize("early_withdrawal", ["allowed", "with_penalty", None])
def test_a_deposit_that_may_be_withdrawn_early_or_does_not_say_is_not_restricted(
    early_withdrawal: str | None,
) -> None:
    assert (
        derived_restriction("term_deposit", (terms(early_withdrawal),), OCTOBER_31)
        is None
    )


def test_a_deposit_is_not_restricted_before_its_first_terms() -> None:
    locked = (terms("not_allowed", effective_on=OCTOBER_31),)

    assert derived_restriction("term_deposit", locked, date(2026, 10, 30)) is None


def test_the_terms_in_effect_on_the_day_decide() -> None:
    versions = (
        terms("not_allowed"),
        terms("allowed", effective_on=date(2026, 12, 1)),
    )

    assert derived_restriction("term_deposit", versions, OCTOBER_31) == "contractual"
    assert derived_restriction("term_deposit", versions, date(2026, 12, 1)) is None


def test_without_a_restriction_the_stored_buckets_are_reported_as_they_are() -> None:
    stored: dict[Bucket, Decimal] = {"available": Decimal(4), "blocked": Decimal(2)}

    assert availability_breakdown(stored, None) == Availability(
        available=Decimal(4),
        blocked=Decimal(2),
        contractually_restricted=Decimal(0),
        pension_restricted=Decimal(0),
        in_transit=Decimal(0),
    )


@pytest.mark.parametrize(
    ("restriction", "contractually_restricted", "pension_restricted"),
    [
        ("contractual", Decimal(2000), Decimal(0)),
        ("pension", Decimal(0), Decimal(2000)),
    ],
    ids=["contractual", "pension"],
)
def test_a_restriction_takes_the_available_units(
    restriction: Restriction,
    contractually_restricted: Decimal,
    pension_restricted: Decimal,
) -> None:
    stored: dict[Bucket, Decimal] = {"available": Decimal(2000)}

    assert availability_breakdown(stored, restriction) == Availability(
        available=Decimal(0),
        blocked=Decimal(0),
        contractually_restricted=contractually_restricted,
        pension_restricted=pension_restricted,
        in_transit=Decimal(0),
    )


def test_blocked_units_are_counted_once_under_a_restriction() -> None:
    stored: dict[Bucket, Decimal] = {"available": Decimal(5), "blocked": Decimal(1)}

    breakdown = availability_breakdown(stored, "pension")

    assert (breakdown.blocked, breakdown.pension_restricted) == (Decimal(1), Decimal(5))
    assert breakdown.available == 0


def test_a_shortfall_is_not_restricted() -> None:
    stored: dict[Bucket, Decimal] = {"available": Decimal(-5)}

    breakdown = availability_breakdown(stored, "pension")

    assert (breakdown.available, breakdown.pension_restricted) == (
        Decimal(-5),
        Decimal(0),
    )


def test_units_in_transit_are_all_in_transit() -> None:
    stored: dict[Bucket, Decimal] = {"in_transit": Decimal(4)}

    assert availability_breakdown(stored, None) == Availability(
        available=Decimal(0),
        blocked=Decimal(0),
        contractually_restricted=Decimal(0),
        pension_restricted=Decimal(0),
        in_transit=Decimal(4),
    )


@pytest.mark.parametrize("restriction", [None, "contractual", "pension"])
def test_the_parts_add_up_to_the_holding(restriction: Restriction | None) -> None:
    stored: dict[Bucket, Decimal] = {
        "available": Decimal("7.5"),
        "blocked": Decimal("2.25"),
        "in_transit": Decimal("0.25"),
    }

    breakdown = availability_breakdown(stored, restriction)

    assert sum(
        (
            breakdown.available,
            breakdown.blocked,
            breakdown.contractually_restricted,
            breakdown.pension_restricted,
            breakdown.in_transit,
        ),
        Decimal(0),
    ) == Decimal(10)

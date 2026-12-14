"""Valued holdings grouped for the portfolio summary (docs/api.md#ledger-and-portfolio)."""

from fractions import Fraction

import pytest

from src.common.ids import new_id
from src.portfolio.core.grouping import (
    GroupBy,
    Location,
    group_key,
    group_valuations,
)
from src.portfolio.core.valuation import Totals, Valuation

BANK_A = new_id()
CURRENT = Location("bank", BANK_A, custody_country=None, institution_country="GE")
VALUED = Valuation(Fraction(100), Fraction(100), "USD")


@pytest.mark.parametrize(
    ("by", "key"),
    [
        ("account_kind", "bank"),
        ("institution", str(BANK_A)),
        ("country", "GE"),
        ("currency", "USD"),
    ],
    # Named by what they group by: each xdist worker generates its own BANK_A.
    ids=["account_kind", "institution", "country", "currency"],
)
def test_a_holding_at_an_account_is_grouped_by_what_its_account_says(
    by: GroupBy, key: str
) -> None:
    assert group_key(by, CURRENT, VALUED) == key


def test_the_custody_country_comes_before_the_institutions() -> None:
    custody = Location("brokerage", BANK_A, "CY", institution_country="GE")

    assert group_key("country", custody, VALUED) == "CY"


@pytest.mark.parametrize("by", ["account_kind", "institution", "country"])
def test_units_in_transit_are_at_no_account_so_have_no_key(by: GroupBy) -> None:
    assert group_key(by, None, VALUED) is None


def test_units_in_transit_are_still_grouped_by_their_currency() -> None:
    assert group_key("currency", None, VALUED) == "USD"


def test_an_account_without_an_institution_has_none_to_group_by() -> None:
    wallet = Location("wallet", None, None, None)

    assert group_key("institution", wallet, VALUED) is None
    assert group_key("country", wallet, VALUED) is None


def test_each_group_totals_its_holdings_and_the_unkeyed_come_last() -> None:
    unknown = Valuation(None, None, None, reason="missing_price")
    keyed = [
        ("pension", Valuation(None, None, "RUB", reason="unknown_quantity")),
        (None, Valuation(Fraction(5), Fraction(0), "USD")),
        ("bank", Valuation(Fraction(100), Fraction(60), "USD")),
        ("bank", Valuation(Fraction(170), Fraction(170), "GEL")),
        (None, unknown),
    ]

    groups = group_valuations(keyed)

    assert [(group.key, group.totals) for group in groups] == [
        ("bank", Totals(Fraction(270), Fraction(230), "complete")),
        ("pension", Totals(Fraction(0), Fraction(0), "partial")),
        (None, Totals(Fraction(5), Fraction(0), "partial")),
    ]

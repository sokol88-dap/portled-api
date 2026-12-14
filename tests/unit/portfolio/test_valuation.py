"""Holdings valued in a report currency (docs/accounting.md#valuation-and-report-currency)."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis import strategies as st

from src.common.ids import new_id
from src.portfolio.core.grouping import group_key
from src.portfolio.core.valuation import (
    FxStep,
    Holding,
    Market,
    Quote,
    Totals,
    Valuation,
    index_market,
    quotes_used,
    round_to_minor_units,
    total_valuations,
    value_holding,
)

AS_OF = date(2026, 10, 31)
RECORDED_AT = datetime(2026, 11, 1, 9, tzinfo=UTC)
USD, GEL, EUR, RUB = new_id(), new_id(), new_id(), new_id()
SHARE = new_id()
FIAT_CODES = {USD: "USD", GEL: "GEL", EUR: "EUR", RUB: "RUB"}


def quote(
    asset_id: UUID,
    quote_currency: str,
    price: str,
    quoted_on: date = AS_OF,
    *,
    recorded_at: datetime = RECORDED_AT,
    source: str = "manual",
) -> Quote:
    return Quote(
        new_id(),
        asset_id,
        quote_currency,
        quoted_on,
        Decimal(price),
        source,
        recorded_at,
    )


def market(currency: str, *quotes: Quote, as_of: date = AS_OF) -> Market:
    return index_market(currency, as_of, FIAT_CODES, quotes)


def held(asset_id: UUID, quantity: str | None, available: str | None = None) -> Holding:
    if quantity is None:
        return Holding(asset_id, None, None)
    return Holding(asset_id, Decimal(quantity), Decimal(available or quantity))


def test_an_unknown_quantity_is_unvalued() -> None:
    valuation = value_holding(held(RUB, None), market("USD"))

    assert valuation == Valuation(None, None, "RUB", reason="unknown_quantity")


def test_an_unknown_quantity_keeps_the_currency_its_quote_prices_it_in() -> None:
    valuation = value_holding(
        held(SHARE, None), market("GEL", quote(SHARE, "USD", "11"))
    )

    assert valuation == Valuation(None, None, "USD", reason="unknown_quantity")
    assert group_key("currency", None, valuation) == "USD"


def test_a_quantity_of_zero_is_worth_zero_with_no_price() -> None:
    valuation = value_holding(held(SHARE, "0"), market("USD"))

    assert valuation == Valuation(Fraction("0"), Fraction("0"), None)


def test_cash_in_the_report_currency_has_a_factor_of_one() -> None:
    valuation = value_holding(held(GEL, "2720", "700"), market("GEL"))

    assert valuation == Valuation(Fraction("2720"), Fraction("700"), "GEL")


def test_a_security_priced_in_the_report_currency_is_its_quantity_times_the_price() -> (
    None
):
    price = quote(SHARE, "USD", "12.5")

    valuation = value_holding(held(SHARE, "10", "4"), market("USD", price))

    assert valuation == Valuation(Fraction("125"), Fraction("50"), "USD", (price,))


def test_a_security_without_a_quote_is_unvalued_for_a_missing_price() -> None:
    valuation = value_holding(
        held(SHARE, "10"), market("USD", quote(USD, "GEL", "2.7"))
    )

    assert valuation == Valuation(None, None, None, reason="missing_price")


def test_cash_in_another_currency_converts_through_a_direct_fx_quote() -> None:
    rate = quote(USD, "GEL", "2.70")

    valuation = value_holding(held(USD, "100"), market("GEL", rate))

    assert valuation == Valuation(Fraction("270"), Fraction("270"), "USD", (rate,))


def test_cash_in_another_currency_converts_through_an_inverse_fx_quote() -> None:
    rate = quote(USD, "GEL", "2.70")

    valuation = value_holding(held(GEL, "270"), market("USD", rate))

    assert valuation == Valuation(Fraction(100), Fraction(100), "GEL", (rate,))


def test_a_security_quoted_in_another_currency_takes_one_fx_step() -> None:
    price = quote(SHARE, "EUR", "20")
    rate = quote(EUR, "USD", "1.10")

    valuation = value_holding(held(SHARE, "5"), market("USD", price, rate))

    assert valuation == Valuation(
        Fraction("110"), Fraction("110"), "EUR", (price, rate)
    )


def test_without_an_fx_quote_the_holding_is_unvalued_for_a_missing_rate() -> None:
    price = quote(SHARE, "EUR", "20")

    valuation = value_holding(held(SHARE, "5"), market("USD", price))

    assert valuation == Valuation(None, None, "EUR", reason="missing_fx_rate")


def test_cash_is_never_triangulated_through_a_third_currency() -> None:
    gel_in_eur = quote(GEL, "EUR", "0.34")
    eur_in_usd = quote(EUR, "USD", "1.10")

    valuation = value_holding(held(GEL, "100"), market("USD", gel_in_eur, eur_in_usd))

    assert valuation == Valuation(None, None, "GEL", reason="missing_fx_rate")


def test_a_quote_dated_after_the_day_is_never_used() -> None:
    later = quote(USD, "GEL", "2.75", AS_OF + timedelta(days=1))
    rate = quote(USD, "GEL", "2.70")

    assert market("GEL", later, rate).fx_steps == {"USD": FxStep(rate, inverse=False)}
    assert market("GEL", later).fx_steps == {}


def test_the_latest_quote_on_or_before_the_day_wins() -> None:
    older = quote(SHARE, "USD", "11", AS_OF - timedelta(days=2))
    latest = quote(SHARE, "EUR", "10", AS_OF - timedelta(days=1))

    assert market("USD", older, latest).prices == {SHARE: latest}


def test_a_later_quote_without_a_rate_is_unvalued_though_an_earlier_one_converts() -> (
    None
):
    older = quote(SHARE, "USD", "11", AS_OF - timedelta(days=2))
    latest = quote(SHARE, "EUR", "10", AS_OF - timedelta(days=1))

    valuation = value_holding(held(SHARE, "10"), market("USD", older, latest))

    assert valuation == Valuation(None, None, "EUR", reason="missing_fx_rate")


def test_on_the_same_day_a_quote_in_the_report_currency_is_preferred() -> None:
    in_eur = quote(SHARE, "EUR", "10", recorded_at=RECORDED_AT + timedelta(hours=1))
    in_usd = quote(SHARE, "USD", "11")

    assert market("USD", in_eur, in_usd).prices == {SHARE: in_usd}


def test_of_two_quotes_on_one_day_the_one_recorded_later_wins() -> None:
    first = quote(SHARE, "USD", "11")
    second = quote(SHARE, "USD", "12", recorded_at=RECORDED_AT + timedelta(hours=1))

    assert market("USD", second, first).prices == {SHARE: second}


def test_the_latest_fx_quote_wins_whichever_direction_it_has() -> None:
    direct = quote(USD, "GEL", "2.70", AS_OF - timedelta(days=1))
    inverse = quote(GEL, "USD", "0.37")

    assert market("GEL", direct, inverse).fx_steps == {
        "USD": FxStep(inverse, inverse=True)
    }


def test_the_totals_add_the_valued_holdings_and_note_the_unvalued() -> None:
    valuations = [
        Valuation(Fraction("200"), Fraction("150"), "USD"),
        Valuation(Fraction("0.5"), Fraction("0"), "GEL"),
        Valuation(None, None, "RUB", reason="unknown_quantity"),
    ]

    totals = total_valuations(valuations)

    assert totals == Totals(Fraction("200.5"), Fraction(150), "partial")


def test_with_every_holding_valued_the_coverage_is_complete() -> None:
    totals = total_valuations([Valuation(Fraction("1"), Fraction("1"), "USD")])

    assert totals == Totals(Fraction(1), Fraction(1), "complete")


def test_nothing_held_totals_zero_with_complete_coverage() -> None:
    assert total_valuations([]) == Totals(Fraction(0), Fraction(0), "complete")


def test_a_total_does_not_depend_on_how_holdings_are_split_between_accounts() -> None:
    six_per_usd = market("USD", quote(USD, "GEL", "6"))
    split = [value_holding(held(GEL, "0.01"), six_per_usd) for _ in range(3)]
    whole = [value_holding(held(GEL, "0.03"), six_per_usd)]

    split_total = total_valuations(split).known_total
    whole_total = total_valuations(whole).known_total

    assert split_total == whole_total == Fraction("0.005")
    assert str(round_to_minor_units(split_total, 2)) == "0.00"


def test_a_total_converted_at_several_inverse_rates_is_rounded_exactly() -> None:
    rates = market(
        "USD", quote(USD, "GEL", "3"), quote(USD, "RUB", "6"), quote(USD, "EUR", "9")
    )
    valuations = [
        value_holding(held(asset_id, amount), rates)
        for asset_id, amount in ((GEL, "0.02"), (RUB, "0.07"), (EUR, "0.06"))
    ]

    total = total_valuations(valuations).known_total

    assert str(round_to_minor_units(total, 2)) == "0.02"


def test_a_value_keeps_every_digit_of_its_stored_quantity_and_price() -> None:
    amount = "2500000000000000.000000000000000001"
    price = quote(SHARE, "USD", amount)

    valuation = value_holding(held(SHARE, amount), market("USD", price))
    total = total_valuations([valuation]).known_total

    assert str(round_to_minor_units(total, 2)) == "6250000000000000000000000000000.01"


def test_each_quote_used_is_listed_once_by_asset_and_currency() -> None:
    rate = quote(USD, "GEL", "2.70")
    price = quote(SHARE, "EUR", "20")
    eur = quote(EUR, "GEL", "2.95")
    valuations = [
        Valuation(Fraction("270"), Fraction("270"), "USD", (rate,)),
        Valuation(Fraction("100"), Fraction("100"), "GEL", (rate,)),
        Valuation(Fraction("59"), Fraction("59"), "EUR", (price, eur)),
    ]

    used = quotes_used(valuations)

    assert used == sorted(
        [rate, price, eur], key=lambda q: (q.asset_id, q.quote_currency)
    )


def test_quotes_used_of_one_asset_and_currency_are_listed_by_day() -> None:
    later = quote(SHARE, "EUR", "21")
    earlier = quote(SHARE, "EUR", "20", AS_OF - timedelta(days=1))
    valuations = [
        Valuation(Fraction("21"), Fraction("21"), "EUR", (later,)),
        Valuation(Fraction("20"), Fraction("20"), "EUR", (earlier,)),
    ]

    assert quotes_used(valuations) == [earlier, later]


@pytest.mark.parametrize(
    ("amount", "minor_units", "rounded"),
    [
        ("2720", 2, "2720.00"),
        ("0.125", 2, "0.12"),
        ("0.135", 2, "0.14"),
        ("100.5", 0, "100"),
        ("101.5", 0, "102"),
        ("1.23456", 3, "1.235"),
        ("1.23456", None, "1.234560000000000000"),
        ("100", None, "100.000000000000000000"),
        ("-0.001", 2, "0.00"),
        ("1E+57", 2, f"1{'0' * 57}.00"),
        (f"{'9' * 57}.999", 2, f"1{'0' * 57}.00"),
    ],
    ids=[
        "whole",
        "half-to-even-down",
        "half-to-even-up",
        "yen-down",
        "yen-up",
        "three-places",
        "no-minor-units-at-the-stored-scale",
        "no-minor-units-whole",
        "no-negative-zero",
        "beyond-the-ledger-precision",
        "carried-into-a-new-digit",
    ],
)
def test_a_total_is_rounded_half_to_even_to_the_currencys_minor_units(
    amount: str, minor_units: int | None, rounded: str
) -> None:
    total = round_to_minor_units(Fraction(amount), minor_units)

    assert str(total) == rounded


days_after = st.integers(min_value=1, max_value=3650).map(timedelta)
prices = st.decimals(min_value=Decimal("0.000001"), max_value=Decimal(10**6), places=6)


@given(days_after, prices)
def test_a_later_quote_never_changes_an_earlier_valuation(
    later_by: timedelta, later_price: Decimal
) -> None:
    rate = quote(USD, "GEL", "2.70")
    later = quote(USD, "GEL", str(later_price), AS_OF + later_by)
    holding = held(GEL, "270")

    with_later = value_holding(holding, market("USD", rate, later))

    assert with_later == value_holding(holding, market("USD", rate))

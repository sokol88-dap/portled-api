"""Reading amounts, dates and currencies with a document's own conventions
(docs/import-pipeline.md#validation-checks)."""

import csv
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from src.imports.core.conventions import (
    ISO_4217,
    amounts_in,
    currencies_named,
    dates_in,
    has_ambiguous_currency_symbol,
    names_currency,
)
from src.imports.core.results import DateConvention, NumberConvention

POINT = NumberConvention(
    decimal_separator=".", thousands_separator=",", negative_style="minus_sign"
)
COMMA_SPACE = NumberConvention(
    decimal_separator=",", thousands_separator=" ", negative_style="minus_sign"
)
COMMA_POINT = NumberConvention(
    decimal_separator=",", thousands_separator=".", negative_style="parentheses"
)
TRAILING = NumberConvention(
    decimal_separator=".", thousands_separator=None, negative_style="trailing_minus"
)
DEBIT_CREDIT = NumberConvention(
    decimal_separator=".",
    thousands_separator=None,
    negative_style="debit_credit_columns",
)
POINT_ONLY = NumberConvention(
    decimal_separator=".", thousands_separator=None, negative_style="minus_sign"
)
DMY_DOTS = DateConvention(order="DMY", separator=".")
CURRENCIES = (
    Path(__file__).parents[3] / "src" / "migrations" / "data" / "iso4217_currencies.csv"
)
MDY_SLASHES = DateConvention(order="MDY", separator="/")
YMD_COMPACT = DateConvention(order="YMD", separator=None)


def signed(
    text: str, numbers: NumberConvention, dates: DateConvention = DMY_DOTS
) -> list[Decimal | None]:
    """Each amount's signed value, or ``None`` where its sign is unclear."""
    return [reading.signed for reading in amounts_in(text, numbers, dates)]


@pytest.mark.parametrize(
    ("text", "convention", "amounts"),
    [
        ("05.11.2026 | Salary | 1,200.00 | GEL", POINT, [Decimal("1200.00")]),
        ("Card payment | -45.50 | GEL", POINT, [Decimal("-45.50")]),
        ("Refund | +45.50 | GEL", POINT, [Decimal("45.50")]),
        ("Оплата 1 234,56 ₽", COMMA_SPACE, [Decimal("1234.56")]),
        ("Оплата 1\u00a0234,56 ₽", COMMA_SPACE, [Decimal("1234.56")]),
        ("Gebühr (1.234,50) EUR", COMMA_POINT, [Decimal("-1234.50")]),
        ("Fee 12.50- USD", TRAILING, [Decimal("-12.50")]),
        ("Interest 2.15 and tax 0.30", POINT, [Decimal("2.15"), Decimal("0.30")]),
    ],
    ids=[
        "thousands-comma",
        "minus-sign",
        "plus-sign",
        "space-thousands",
        "no-break-space-thousands",
        "parentheses",
        "trailing-minus",
        "two-amounts",
    ],
)
def test_amounts_are_read_with_the_documents_number_convention(
    text: str, convention: NumberConvention, amounts: list[Decimal]
) -> None:
    assert signed(text, convention) == amounts


@pytest.mark.parametrize(
    ("text", "convention"),
    [
        ("Card payment - 45.50", POINT),
        ("Card payment (45.50", POINT),
        ("Card payment 45.50) GEL", POINT),
        ("Card payment (45.50)", POINT),
        ("Card payment 45.50-", POINT),
        ("Card payment -45,50", COMMA_POINT),
        ("Card payment -45.50", TRAILING),
        ("Card payment -45.50", DEBIT_CREDIT),
    ],
    ids=[
        "detached-minus",
        "unmatched-open-parenthesis",
        "unmatched-close-parenthesis",
        "parentheses-in-a-minus-document",
        "trailing-minus-in-a-minus-document",
        "minus-in-a-parentheses-document",
        "minus-in-a-trailing-minus-document",
        "minus-in-a-debit-credit-document",
    ],
)
def test_a_sign_the_convention_does_not_declare_is_unclear_never_positive(
    text: str, convention: NumberConvention
) -> None:
    assert signed(text, convention) == [None]


@pytest.mark.parametrize(
    "text",
    [
        "Card payment -₾45.50",
        "Card payment -\u00a045.50",
        "Card payment -\u202f45.50",
        "Card payment - GEL 45.50",
        "Card payment (€45.50)",
        "Card payment (45.50 GEL)",
    ],
    ids=[
        "minus-before-a-symbol",
        "minus-and-no-break-space",
        "minus-and-narrow-space",
        "minus-before-a-code",
        "parentheses-around-a-symbol",
        "parentheses-around-a-code",
    ],
)
def test_a_sign_apart_from_its_number_is_unclear_never_positive(text: str) -> None:
    assert signed(text, POINT) == [None]


def test_a_trailing_minus_apart_from_its_number_is_unclear() -> None:
    assert signed("Fee 12.50 ₾-", TRAILING) == [None]


def test_a_reading_spans_a_sign_apart_from_its_number() -> None:
    """So an excerpt that leaves the sign out cuts the reading."""
    text = "Card payment -₾45.50"

    (reading,) = amounts_in(text, POINT, DMY_DOTS)

    assert text[reading.start : reading.end] == "-₾45.50"


def test_an_amount_keeps_every_digit_of_its_sign_and_magnitude() -> None:
    """Negating or taking the magnitude in a 28-digit context would round
    ...345678 and ...345679 to one number."""
    text = "Balance -12345678901234567890.123456789012345678"

    (reading,) = amounts_in(text, POINT, DMY_DOTS)

    assert reading.signed == Decimal("-12345678901234567890.123456789012345678")
    assert reading.magnitude != Decimal("12345678901234567890.123456789012345679")


@pytest.mark.parametrize(
    ("text", "dates"),
    [
        ("01.11.2026", DMY_DOTS),
        ("2026-11-01", DMY_DOTS),
        ("11/01/2026", MDY_SLASHES),
        ("20261112", YMD_COMPACT),
        ("10:30", DMY_DOTS),
        ("rows 8-10", DMY_DOTS),
    ],
    ids=[
        "dotted-date",
        "iso-date",
        "slashed-date",
        "compact-date",
        "time",
        "range",
    ],
)
def test_dates_times_and_ranges_are_not_amounts(
    text: str, dates: DateConvention
) -> None:
    assert amounts_in(text, POINT, dates) == []


def test_an_amount_beside_a_compact_date_is_read() -> None:
    assert signed("20261112 | Fee | -5.00", POINT, YMD_COMPACT) == [Decimal("-5.00")]


def test_a_decimal_comma_is_not_read_as_a_point() -> None:
    """With a decimal point and no thousands separator, "45,50" is two numbers,
    never 45.50."""
    convention = NumberConvention(
        decimal_separator=".", thousands_separator=None, negative_style="minus_sign"
    )

    assert Decimal("45.50") not in signed("Card payment 45,50", convention)


def test_a_convention_with_one_separator_for_both_reads_no_amount() -> None:
    """ "1.234" could be either number: no amount is guessed."""
    convention = NumberConvention(
        decimal_separator=".", thousands_separator=".", negative_style="minus_sign"
    )

    assert amounts_in("Salary 1.234", convention, DMY_DOTS) == []


def test_a_reading_knows_where_it_stands_in_the_text() -> None:
    text = "12.11.2026 | Card payment | -45.50 | GEL"

    (reading,) = amounts_in(text, POINT, DMY_DOTS)
    (day,) = dates_in(text, DMY_DOTS)

    assert text[reading.start : reading.end] == "-45.50"
    assert (text[day.start : day.end], day.day) == ("12.11.2026", date(2026, 11, 12))


@given(
    st.decimals(
        min_value=Decimal(-999999999),
        max_value=Decimal(999999999),
        places=2,
        allow_nan=False,
        allow_infinity=False,
    )
)
def test_an_amount_written_in_the_convention_reads_back_exactly(
    amount: Decimal,
) -> None:
    sign = "-" if amount < 0 else ""
    written = f"{abs(amount):,.2f}".replace(",", " ").replace(".", ",")

    assert signed(f"Amount {sign}{written} RUB", COMMA_SPACE) == [amount]


@pytest.mark.parametrize(
    ("text", "convention", "found"),
    [
        ("05.11.2026 | Salary", DMY_DOTS, {date(2026, 11, 5)}),
        ("11/05/2026 deposit", MDY_SLASHES, {date(2026, 11, 5)}),
        ("on 5.11.2026", DMY_DOTS, {date(2026, 11, 5)}),
        ("2026-11-05", DateConvention(order="YMD", separator="-"), {date(2026, 11, 5)}),
        ("20261105", YMD_COMPACT, {date(2026, 11, 5)}),
    ],
    ids=["dmy", "mdy", "no-leading-zero", "ymd", "no-separator"],
)
def test_dates_are_read_with_the_documents_date_convention(
    text: str, convention: DateConvention, found: set[date]
) -> None:
    assert {reading.day for reading in dates_in(text, convention)} == found


def test_a_date_is_read_in_its_order_only() -> None:
    """05.11.2026 is the 5th of November in a DMY document, never the 11th of May."""
    assert [reading.day for reading in dates_in("05.11.2026", DMY_DOTS)] == [
        date(2026, 11, 5)
    ]


@pytest.mark.parametrize(
    "text",
    ["31.02.2026", "05.11.26", "05/11/2026", "1200.00"],
    ids=["no-such-day", "two-digit-year", "other-separator", "amount"],
)
def test_text_that_is_no_date_in_the_convention_gives_none(text: str) -> None:
    assert dates_in(text, DMY_DOTS) == []


@pytest.mark.parametrize(
    ("text", "code", "named"),
    [
        ("12.11.2026 | Card payment | -45.50 | GEL", "GEL", True),
        ("Interest 20.00 ₾", "GEL", True),
        ("Fee 2.00 €", "EUR", True),
        ("Paid 20.00 $", "USD", False),
        ("ANGELA paid 20.00", "GEL", False),
        ("Paid 20.00 USD", "GEL", False),
    ],
    ids=["code", "gel-symbol", "euro-symbol", "dollar", "inside-a-word", "other"],
)
def test_a_currency_is_named_by_its_code_or_its_own_symbol(
    text: str, code: str, named: bool
) -> None:
    assert names_currency(text, code) is named


@pytest.mark.parametrize(
    ("text", "named"),
    [
        ("Paid 20.00 USD", {"USD"}),
        ("Fee 2.00 € on 20.00 GEL", {"EUR", "GEL"}),
        ("ATM withdrawal 20.00", set[str]()),
        ("Paid 20.00 $", set[str]()),
    ],
    ids=["code", "symbol-and-code", "not-a-currency", "ambiguous-symbol"],
)
def test_the_currencies_a_text_names_are_its_codes_and_own_symbols(
    text: str, named: set[str]
) -> None:
    assert currencies_named(text) == named


@pytest.mark.parametrize(
    ("text", "ambiguous"),
    [
        ("Paid 20.00 $", True),
        ("Paid ¥500", True),
        ("Paid 100 kr", True),
        ("Paid 20.00 USD", False),
        ("Paid 20.00 €", False),
    ],
    ids=["dollar", "yen-or-yuan", "krona-or-krone", "code", "euro"],
)
def test_a_symbol_several_currencies_use_is_ambiguous(
    text: str, ambiguous: bool
) -> None:
    assert has_ambiguous_currency_symbol(text) is ambiguous


def test_the_currencies_read_are_the_repositorys_iso_4217_codes() -> None:
    with CURRENCIES.open(encoding="utf-8") as rows:
        codes = {row["code"] for row in csv.DictReader(rows)}

    assert codes == ISO_4217


@pytest.mark.parametrize("code", ["XCG", "ZWG", "XAU"])
def test_a_code_of_the_repositorys_currencies_is_named(code: str) -> None:
    assert currencies_named(f"Paid 20.00 {code}") == {code}


@pytest.mark.parametrize("code", ["ATM", "POS"])
def test_three_capitals_that_are_no_iso_code_name_no_currency(code: str) -> None:
    assert not names_currency(f"Paid 20.00 {code}", code)
    assert currencies_named(f"Paid 20.00 {code}") == set()


@pytest.mark.parametrize("symbol", ["£", "₹", "₺", "₩"])
def test_a_symbol_not_known_as_one_currencys_is_ambiguous(symbol: str) -> None:
    assert has_ambiguous_currency_symbol(f"Paid {symbol}20.00")
    assert currencies_named(f"Paid {symbol}20.00") == set()


@pytest.mark.parametrize(
    ("text", "convention"),
    [
        ("Card payment -1'234.50", POINT),
        ("Card payment -1 234.50", POINT_ONLY),
        ("Card payment -1\u00a0234.50", POINT_ONLY),
        ("Card payment 1,234.50", POINT_ONLY),
        ("Card payment 12 345 678.50", POINT_ONLY),
    ],
    ids=["apostrophe", "space", "no-break-space", "comma", "two-groups"],
)
def test_a_number_grouped_in_a_way_the_convention_does_not_declare_is_no_amount(
    text: str, convention: NumberConvention
) -> None:
    """Neither 234.50 nor 1234.50: no part of it is read."""
    assert amounts_in(text, convention, DMY_DOTS) == []


def test_a_date_beside_an_amount_is_no_grouping() -> None:
    assert signed("on 30.11.2026 2.15 GEL", POINT_ONLY) == [Decimal("2.15")]


@pytest.mark.parametrize(
    "text",
    [
        "Amount:\u221245.50 GEL",
        "Card payment -1\u2019234.50",
        "Card payment -1'23.50",
        "Card payment (45.50",
    ],
    ids=[
        "unicode-minus-after-a-colon",
        "typographic-apostrophe",
        "short-group",
        "open",
    ],
)
def test_no_amount_is_read_from_inside_a_signed_or_grouped_token(text: str) -> None:
    """A reading never starts after a sign or a grouping mark it couldn't take,
    so no part of the token reads as a positive amount."""
    assert all(
        reading.negative is not False for reading in amounts_in(text, POINT, DMY_DOTS)
    )


@pytest.mark.parametrize("gap", [41, 400], ids=["41-spaces", "400-spaces"])
def test_a_sign_however_far_apart_from_its_number_is_unclear(gap: int) -> None:
    assert signed("Card payment -" + " " * gap + "45.50", POINT) == [None]


# Step 3.6.1: dashes and grouping spaces the convention doesn't declare


@pytest.mark.parametrize(
    "text",
    [
        "Card payment \u201345.50",
        "Card payment \u201445.50",
        "Card payment \u201245.50",
        "Card payment \u201045.50",
        "Card payment \u2013 45.50",
        "Card payment 45.50\u2013",
    ],
    ids=[
        "en-dash",
        "em-dash",
        "figure-dash",
        "hyphen",
        "en-dash-apart",
        "trailing-en-dash",
    ],
)
def test_a_dash_other_than_the_minus_leaves_the_sign_unclear(text: str) -> None:
    assert signed(text, POINT) == [None]


@pytest.mark.parametrize(
    ("text", "amounts"),
    [
        ("Card payment -45.50", [Decimal("-45.50")]),
        ("Card payment \u221245.50", [Decimal("-45.50")]),
    ],
    ids=["hyphen-minus", "minus-sign"],
)
def test_the_minus_and_its_unicode_sign_are_the_declared_minus(
    text: str, amounts: list[Decimal]
) -> None:
    assert signed(text, POINT) == amounts


def test_a_reading_spans_the_dash_it_could_not_take() -> None:
    """So an excerpt that leaves the dash out cuts the reading."""
    text = "Card payment \u201345.50"

    (reading,) = amounts_in(text, POINT, DMY_DOTS)

    assert text[reading.start : reading.end] == "\u201345.50"


@pytest.mark.parametrize(
    ("text", "convention"),
    [
        ("Card payment -1  234.50", POINT_ONLY),
        (
            "Card payment -1  234.50",
            COMMA_SPACE.model_copy(update={"decimal_separator": "."}),
        ),
        ("Card payment -1\u00a0\u00a0234.50", POINT_ONLY),
        ("Card payment -1 \u202f234.50", POINT_ONLY),
    ],
    ids=["two-spaces", "two-spaces-in-a-space-document", "two-no-break", "mixed"],
)
def test_a_group_behind_a_run_of_spaces_is_part_of_the_number(
    text: str, convention: NumberConvention
) -> None:
    """Neither -1 nor 234.50 is read: no part of it is a positive amount."""
    assert amounts_in(text, convention, DMY_DOTS) == []


def test_one_space_of_a_space_grouping_document_still_groups() -> None:
    space = COMMA_SPACE.model_copy(update={"decimal_separator": "."})

    assert signed("Card payment -1 234.50", space) == [Decimal("-1234.50")]


@pytest.mark.parametrize(
    "text",
    [
        "Card payment -1\u2009\u2009234.50",
        "Card payment -1\u2009 234.50",
        "Card payment -1 \t234.50",
        "Card payment -1\u00a0 \u202f234.50",
    ],
    ids=["two-thin-spaces", "thin-and-space", "space-and-tab", "three-kinds"],
)
def test_a_group_behind_any_run_of_horizontal_spaces_is_part_of_the_number(
    text: str,
) -> None:
    assert amounts_in(text, POINT_ONLY, DMY_DOTS) == []


def test_a_number_on_the_next_line_is_its_own() -> None:
    assert signed("Card payment -1\n\n234.50", POINT_ONLY) == [
        Decimal(-1),
        Decimal("234.50"),
    ]


# Review 2 of step 3.6.1


@pytest.mark.parametrize(
    "text",
    [
        "Refund -1234  567.89",
        "Refund -1234 567.89",
        "Refund -1234\u2009\u2009567.89",
        "Refund -1234\u2009567.89",
    ],
    ids=["two-spaces", "one-space", "two-thin-spaces", "one-thin-space"],
)
def test_digits_of_any_length_before_a_spaced_group_are_part_of_the_number(
    text: str,
) -> None:
    """Neither -1234 nor 567.89 is read."""
    assert amounts_in(text, POINT_ONLY, DMY_DOTS) == []


def test_a_space_grouping_documents_long_number_is_still_read() -> None:
    space = COMMA_SPACE.model_copy(update={"decimal_separator": "."})

    assert signed("Refund -1 234 567.89", space) == [Decimal("-1234567.89")]


def test_a_compact_date_before_an_amount_is_no_grouping() -> None:
    assert signed("20261112 100.00", POINT_ONLY, YMD_COMPACT) == [Decimal("100.00")]


# Review 3 of step 3.6.1

YMD_DASHES = DateConvention(order="YMD", separator="-")


@pytest.mark.parametrize(
    ("text", "dates"),
    [
        ("2026-11-12 123  456.50 GEL", YMD_DASHES),
        ("Refund -1234,567  890.50", DMY_DOTS),
        ("Refund -1  23.50", DMY_DOTS),
    ],
    ids=["after-a-date", "comma-then-spaces", "short-group"],
)
def test_a_run_of_digits_the_convention_cant_read_whole_gives_no_amount(
    text: str, dates: DateConvention
) -> None:
    assert amounts_in(text, POINT_ONLY, dates) == []


@pytest.mark.parametrize(
    ("text", "convention", "dates", "amounts"),
    [
        ("2026-11-12 456.50 GEL", POINT_ONLY, YMD_DASHES, [Decimal("456.50")]),
        (
            "Paid 45.50  954.50",
            POINT_ONLY,
            DMY_DOTS,
            [Decimal("45.50"), Decimal("954.50")],
        ),
        ("Paid 1,234,567.50", POINT, DMY_DOTS, [Decimal("1234567.50")]),
    ],
    ids=["date-then-amount", "amounts-apart", "declared-grouping"],
)
def test_numbers_the_convention_reads_whole_stay_amounts(
    text: str,
    convention: NumberConvention,
    dates: DateConvention,
    amounts: list[Decimal],
) -> None:
    assert signed(text, convention, dates) == amounts


@pytest.mark.parametrize(
    "text",
    ["Refund \u2013+45.50", "Refund - +45.50"],
    ids=["en-dash-then-plus", "minus-apart-then-plus"],
)
def test_a_sign_beside_another_sign_leaves_it_unclear(text: str) -> None:
    assert signed(text, POINT) == [None]


def test_a_minus_after_a_plus_is_never_positive() -> None:
    assert all(
        reading.negative is not False
        for reading in amounts_in("Refund +-45.50", POINT, DMY_DOTS)
    )


def test_a_plus_alone_is_positive() -> None:
    assert signed("Refund +45.50 GEL", POINT) == [Decimal("45.50")]


# Review 4 of step 3.6.1


@pytest.mark.parametrize(
    "text",
    ["Refund \u00b145.50", "Refund - + 45.50", "Refund + 45.50", "Refund \u221345.50"],
    ids=["plus-minus", "minus-and-plus-apart", "plus-apart", "minus-plus"],
)
def test_a_sign_the_number_cant_take_leaves_it_unclear(text: str) -> None:
    assert signed(text, POINT) == [None]


@pytest.mark.parametrize(
    ("text", "convention", "amounts"),
    [
        ("Refund -GEL1  234.50", POINT_ONLY, []),
        ("Refund -USD12 345.00", POINT_ONLY, []),
        ("Refund GEL 1,234.50", POINT, [Decimal("1234.50")]),
    ],
    ids=["code-then-malformed-run", "code-then-spaced-group", "code-then-grouping"],
)
def test_a_run_is_read_whole_whatever_stands_before_it(
    text: str, convention: NumberConvention, amounts: list[Decimal]
) -> None:
    assert signed(text, convention) == amounts

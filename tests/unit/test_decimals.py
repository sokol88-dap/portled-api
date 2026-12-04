"""Decimal strings, the wire format of money, quantities, prices and rates
(docs/api.md#conventions): what is accepted, why the rest is refused, and how a
value is written back."""

from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from src.common.decimals import (
    DECIMAL_STRING,
    InvalidDecimal,
    format_decimal,
    parse_decimal,
)

# NUMERIC(38,18): 20 digits before the point and 18 after it.
LARGEST = "99999999999999999999.999999999999999999"

# Decimal strings as the API writes them: no leading zeros, no plus sign and no
# exponent, with up to 20 digits before the point and 18 after it.
decimal_strings = st.tuples(
    st.sampled_from(["", "-"]),
    st.from_regex(r"0|[1-9][0-9]{0,19}", fullmatch=True),
    st.from_regex(r"(\.[0-9]{1,18})?", fullmatch=True),
).map("".join)


@pytest.mark.parametrize(
    "text",
    ["2700.00", "0.005", "-15.5", "0", "-0", "1000000", LARGEST, f"-{LARGEST}"],
)
def test_a_plain_decimal_string_is_parsed_exactly(text: str) -> None:
    assert parse_decimal(text) == Decimal(text)


def test_the_parsed_value_keeps_its_decimal_places() -> None:
    assert parse_decimal("2700.00").as_tuple() == Decimal("2700.00").as_tuple()


@pytest.mark.parametrize(
    "text",
    [
        "1e5",
        "1E-2",
        "1.5E+3",
        "NaN",
        "nan",
        "sNaN",
        "Infinity",
        "-Infinity",
        "inf",
        "+1",
        " 1",
        "1 ",
        "1\n",
        "1_000",
        "1,5",
        ".5",
        "1.",
        "-",
        "",
        "0x10",
        "١٢٣",
    ],
    ids=[
        "exponent",
        "negative exponent",
        "exponent with fraction",
        "NaN",
        "lowercase NaN",
        "signalling NaN",
        "Infinity",
        "minus Infinity",
        "inf",
        "plus sign",
        "leading space",
        "trailing space",
        "trailing newline",
        "underscore",
        "comma",
        "no integer part",
        "no fraction digits",
        "sign only",
        "empty",
        "hexadecimal",
        "Arabic-Indic digits",
    ],
)
def test_anything_but_a_plain_decimal_string_is_an_invalid_decimal(text: str) -> None:
    with pytest.raises(InvalidDecimal) as refusal:
        parse_decimal(text)

    assert refusal.value.reason == "invalid_decimal"


@pytest.mark.parametrize(
    "text",
    [
        "0.0000000000000000001",
        "1.0000000000000000000",
        "100000000000000000000",
        f"{LARGEST}9",
        f"9{LARGEST}",
    ],
    ids=[
        "19 decimal places",
        "19 decimal places, all zeros",
        "21 digits before the point",
        "largest plus a decimal place",
        "largest plus a digit before the point",
    ],
)
def test_more_digits_than_numeric_38_18_holds_exceed_the_scale(text: str) -> None:
    with pytest.raises(InvalidDecimal) as refusal:
        parse_decimal(text)

    assert refusal.value.reason == "scale_exceeded"


def test_leading_zeros_are_not_counted_as_digits() -> None:
    padded = "0" * 30 + "1.5"

    assert parse_decimal(padded) == Decimal("1.5")


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (Decimal("1E+2"), "100"),
        (Decimal("1.5E+3"), "1500"),
        (Decimal("1E-20"), "0.00000000000000000001"),
        (Decimal("0E-18"), "0.000000000000000000"),
        (Decimal("2700.00"), "2700.00"),
    ],
)
def test_a_value_is_written_in_fixed_point_notation(value: Decimal, text: str) -> None:
    assert format_decimal(value) == text


@given(st.decimals(allow_nan=False, allow_infinity=False))
def test_no_finite_value_is_written_with_an_exponent(value: Decimal) -> None:
    assert DECIMAL_STRING.fullmatch(format_decimal(value))


@given(decimal_strings)
def test_a_decimal_string_round_trips(text: str) -> None:
    assert format_decimal(parse_decimal(text)) == text

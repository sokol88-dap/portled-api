"""The building blocks of request and response models."""

import json
import re
from datetime import date
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel, TypeAdapter, ValidationError

from src.api.schemas import Date, DecimalStr, RateStr, RequestModel, TotalStr


class Lot(RequestModel):
    quantity: DecimalStr


class Trade(RequestModel):
    traded_on: Date


class Position(BaseModel):
    quantity: DecimalStr
    as_of: Date


class Terms(RequestModel):
    rate: RateStr


LARGEST = "99999999999999999999.999999999999999999"
PUBLISHED_PATTERN: str = TypeAdapter(DecimalStr).json_schema()["pattern"]

decimal_strings = st.tuples(
    st.sampled_from(["", "-"]),
    st.from_regex(r"0|[1-9][0-9]{0,19}", fullmatch=True),
    st.from_regex(r"(\.[0-9]{1,18})?", fullmatch=True),
).map("".join)


def digits(count: int) -> st.SearchStrategy[str]:
    return st.text("0123456789", min_size=count, max_size=count)


plain_decimal_strings = st.tuples(
    st.sampled_from(["", "-"]),
    st.integers(1, 24).flatmap(digits),
    st.integers(0, 21).flatmap(digits).map(lambda places: f".{places}" * bool(places)),
).map("".join)


def reasons(invalid: pytest.ExceptionInfo[ValidationError]) -> list[tuple[str, ...]]:
    return [
        (*map(str, error["loc"]), error["type"]) for error in invalid.value.errors()
    ]


def test_a_request_model_refuses_unknown_fields() -> None:
    with pytest.raises(ValidationError) as invalid:
        Lot.model_validate_json('{"quantity": "1", "note": "x"}')

    assert reasons(invalid) == [("note", "extra_forbidden")]


@pytest.mark.parametrize(
    "quantity",
    ["1.5", "15", "1.5e3", "true", "null", "[]"],
    ids=["number", "integer", "number with exponent", "boolean", "null", "list"],
)
def test_a_decimal_sent_as_anything_but_a_string_is_an_invalid_decimal(
    quantity: str,
) -> None:
    with pytest.raises(ValidationError) as invalid:
        Lot.model_validate_json(f'{{"quantity": {quantity}}}')

    assert reasons(invalid) == [("quantity", "invalid_decimal")]


@pytest.mark.parametrize(
    "quantity",
    ["1e5", "NaN", "Infinity", "-Infinity"],
)
def test_a_decimal_string_with_an_exponent_nan_or_infinity_is_an_invalid_decimal(
    quantity: str,
) -> None:
    with pytest.raises(ValidationError) as invalid:
        Lot.model_validate({"quantity": quantity})

    assert reasons(invalid) == [("quantity", "invalid_decimal")]


def test_a_decimal_with_too_many_decimal_places_exceeds_the_scale() -> None:
    with pytest.raises(ValidationError) as invalid:
        Lot.model_validate({"quantity": "0.0000000000000000001"})

    assert reasons(invalid) == [("quantity", "scale_exceeded")]


def test_a_decimal_string_is_parsed_exactly() -> None:
    lot = Lot.model_validate_json('{"quantity": "2700.00"}')

    assert lot.quantity.as_tuple() == Decimal("2700.00").as_tuple()


def test_a_decimal_computed_by_the_service_is_written_without_an_exponent() -> None:
    position = Position(quantity=Decimal("1E+2"), as_of=date(2026, 11, 30))

    assert json.loads(position.model_dump_json()) == {
        "quantity": "100",
        "as_of": "2026-11-30",
    }


def test_a_total_beyond_numeric_38_18_is_written_in_full() -> None:
    total = Decimal("199999999999999999998.000000000000000001")

    assert TypeAdapter(TotalStr).dump_python(total, mode="json") == (
        "199999999999999999998.000000000000000001"
    )


@pytest.mark.parametrize(
    "sent",
    ['"100"', "100", "1e25", '"1E+2"'],
    ids=["string", "number", "float", "exponent"],
)
def test_a_total_is_never_taken_from_a_request(sent: str) -> None:
    with pytest.raises(ValidationError) as refusal:
        TypeAdapter(TotalStr).validate_json(sent)

    assert refusal.value.errors()[0]["type"] == "invalid_decimal"


def test_a_total_is_published_as_a_decimal_string_of_any_length() -> None:
    assert TypeAdapter(TotalStr).json_schema() == {
        "type": "string",
        "pattern": r"^-?[0-9]+(\.[0-9]+)?$",
    }


def test_a_decimal_is_published_as_a_string_within_numeric_38_18() -> None:
    assert TypeAdapter(DecimalStr).json_schema() == {
        "type": "string",
        "pattern": r"^-?0*[0-9]{1,20}(\.[0-9]{1,18})?$",
    }


@pytest.mark.parametrize(
    ("text", "accepted"),
    [
        (LARGEST, True),
        (f"-{LARGEST}", True),
        ("0" * 30 + "1.5", True),
        ("0.0000000000000000001", False),
        ("1" + "0" * 20, False),
        ("1e5", False),
    ],
    ids=[
        "largest",
        "smallest",
        "leading zeros",
        "19 decimal places",
        "21 digits before the point",
        "exponent",
    ],
)
def test_the_published_pattern_holds_the_limits(text: str, accepted: bool) -> None:
    assert bool(re.fullmatch(PUBLISHED_PATTERN, text)) is accepted


@given(plain_decimal_strings)
def test_the_published_pattern_matches_exactly_what_the_api_accepts(
    text: str,
) -> None:
    try:
        Lot.model_validate({"quantity": text})
        accepted = True
    except ValidationError:
        accepted = False

    assert bool(re.fullmatch(PUBLISHED_PATTERN, text)) is accepted


@given(decimal_strings)
def test_a_decimal_string_round_trips_through_json(text: str) -> None:
    lot = Lot.model_validate_json(json.dumps({"quantity": text}))

    assert lot.quantity.as_tuple() == Decimal(text).as_tuple()
    assert json.loads(lot.model_dump_json()) == {"quantity": text}


def test_a_rate_is_published_as_a_string_within_numeric_12_8() -> None:
    assert TypeAdapter(RateStr).json_schema() == {
        "type": "string",
        "pattern": r"^-?0*[0-9]{1,4}(\.[0-9]{1,8})?$",
    }


@pytest.mark.parametrize("rate", ["9999.99999999", "-0.5", "4.00"])
def test_a_rate_within_numeric_12_8_is_parsed_exactly(rate: str) -> None:
    terms = Terms.model_validate({"rate": rate})

    assert terms.rate.as_tuple() == Decimal(rate).as_tuple()


@pytest.mark.parametrize(
    "rate",
    ["10000", "0.123456789", "4.000000000"],
    ids=["5 digits before the point", "9 decimal places", "9 places of zeros"],
)
def test_a_rate_beyond_numeric_12_8_exceeds_the_scale(rate: str) -> None:
    """PostgreSQL would refuse the first and round the others."""
    with pytest.raises(ValidationError) as invalid:
        Terms.model_validate({"rate": rate})

    assert reasons(invalid) == [("rate", "scale_exceeded")]


@pytest.mark.parametrize("rate", ["4", "4.5", '"4e0"'])
def test_a_rate_is_a_plain_decimal_string(rate: str) -> None:
    with pytest.raises(ValidationError) as invalid:
        Terms.model_validate_json(f'{{"rate": {rate}}}')

    assert reasons(invalid) == [("rate", "invalid_decimal")]


def test_a_business_date_is_parsed() -> None:
    trade = Trade.model_validate_json('{"traded_on": "2026-11-30"}')

    assert trade.traded_on == date(2026, 11, 30)


@pytest.mark.parametrize(
    "traded_on",
    [
        '"2026-02-30"',
        '"30.11.2026"',
        '"20261130"',
        '"2026-11-30T00:00:00"',
        '"2026-11-30 "',
        '"2026-W48-1"',
        "1764460800",
        "null",
    ],
    ids=[
        "no such day",
        "day first",
        "basic format",
        "timestamp at midnight",
        "trailing space",
        "week date",
        "unix time",
        "null",
    ],
)
def test_anything_but_yyyy_mm_dd_is_an_invalid_date(traded_on: str) -> None:
    with pytest.raises(ValidationError) as invalid:
        Trade.model_validate_json(f'{{"traded_on": {traded_on}}}')

    assert reasons(invalid) == [("traded_on", "invalid_date")]

"""The building blocks of every feature's wire models: the base request model,
decimal strings and business dates (docs/api.md#conventions)."""

import re
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Annotated, Final, LiteralString

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    PlainSerializer,
    PlainValidator,
    StringConstraints,
    WithJsonSchema,
)
from pydantic_core import PydanticCustomError

from src.common.decimals import (
    STORABLE_DECIMAL_STRING,
    STORABLE_RATE_STRING,
    InvalidDecimal,
    format_decimal,
    parse_decimal,
)
from src.common.errors import INVALID_DATE, INVALID_DECIMAL

_DECIMAL_MESSAGE: Final = (
    'Send a decimal string such as "2700.00", without an exponent, with at most'
    " 20 digits before the point and 18 after it."
)
_RATE_MESSAGE: Final = (
    'Send a rate as a decimal string such as "4.25", without an exponent, with at'
    " most 4 digits before the point and 8 after it."
)
_DATE_MESSAGE: Final = "Send a date as YYYY-MM-DD."
# YYYY-MM-DD only. date.fromisoformat() alone would also take 20261130 and
# 2026-W48-1.
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


class RequestModel(BaseModel):
    """The base of every request body, JSON or form, and of every query string. An
    unknown field is refused, which also refuses an ``owner_id``: the error
    envelope reports that one as an owner override
    (docs/security.md#owner-override)."""

    model_config = ConfigDict(extra="forbid")


def _decimal_within(
    storable: re.Pattern[str], message: LiteralString
) -> Callable[[object], Decimal]:
    """The validator of a decimal string that ``storable`` holds."""

    def decimal(value: object) -> Decimal:
        """A decimal string, or a ``Decimal`` the service computed, held to the
        same rules. A JSON number is refused: it arrives as an int or a float,
        and a float may already have lost digits."""
        if isinstance(value, Decimal):
            value = format_decimal(value)
        if not isinstance(value, str):
            raise PydanticCustomError(INVALID_DECIMAL, message)
        try:
            return parse_decimal(value, storable)
        except InvalidDecimal as invalid:
            raise PydanticCustomError(invalid.reason, message) from None

    return decimal


# Money, a quantity or a price: a Decimal in Python, a decimal string on the wire.
DecimalStr = Annotated[
    Decimal,
    PlainValidator(_decimal_within(STORABLE_DECIMAL_STRING, _DECIMAL_MESSAGE)),
    PlainSerializer(format_decimal, return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "pattern": STORABLE_DECIMAL_STRING.pattern}),
]
# A rate, such as an interest rate in percent a year, which NUMERIC(12,8) holds.
RateStr = Annotated[
    Decimal,
    PlainValidator(_decimal_within(STORABLE_RATE_STRING, _RATE_MESSAGE)),
    PlainSerializer(format_decimal, return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "pattern": STORABLE_RATE_STRING.pattern}),
]


def _business_date(value: object) -> date:
    """A ``YYYY-MM-DD`` string, or a ``date`` the service built."""
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not _ISO_DATE.fullmatch(value):
        raise PydanticCustomError(INVALID_DATE, _DATE_MESSAGE)
    try:
        return date.fromisoformat(value)
    except ValueError:
        # A day the calendar doesn't have, such as 2026-02-30.
        raise PydanticCustomError(INVALID_DATE, _DATE_MESSAGE) from None


# A business date: the calendar date the source states, written YYYY-MM-DD.
Date = Annotated[date, BeforeValidator(_business_date)]

# Text that PostgreSQL can store: its text type can't hold the NUL character.
# Whichever the driver, a value with one would fail only once the query is sent.
_STORABLE_TEXT: Final = r"^[^\x00]*$"

# A name, a label or a search: text of at least one character.
Text = Annotated[str, StringConstraints(min_length=1, pattern=_STORABLE_TEXT)]

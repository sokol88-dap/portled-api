"""Shared wire types: the request base model, decimal strings and dates."""

import re
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Final, Literal, LiteralString
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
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
from src.ledger.core.balances import HistoryStatus

_DECIMAL_MESSAGE: Final = (
    'Send a decimal string such as "2700.00", without an exponent, with at most'
    " 20 digits before the point and 18 after it."
)
_RATE_MESSAGE: Final = (
    'Send a rate as a decimal string such as "4.25", without an exponent, with at'
    " most 4 digits before the point and 8 after it."
)
_DATE_MESSAGE: Final = "Send a date as YYYY-MM-DD."
# date.fromisoformat() alone would also take 20261130 and 2026-W48-1.
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


class RequestModel(BaseModel):
    """Refuse unknown fields, ``owner_id`` among them."""

    model_config = ConfigDict(extra="forbid")


def _decimal_within(
    storable: re.Pattern[str], message: LiteralString
) -> Callable[[object], Decimal]:

    def decimal(value: object) -> Decimal:
        """Refuse a JSON number: a float may already have lost digits."""
        if isinstance(value, Decimal):
            value = format_decimal(value)
        if not isinstance(value, str):
            raise PydanticCustomError(INVALID_DECIMAL, message)
        try:
            return parse_decimal(value, storable)
        except InvalidDecimal as invalid:
            raise PydanticCustomError(invalid.reason, message) from None

    return decimal


DecimalStr = Annotated[
    Decimal,
    PlainValidator(_decimal_within(STORABLE_DECIMAL_STRING, _DECIMAL_MESSAGE)),
    PlainSerializer(format_decimal, return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "pattern": STORABLE_DECIMAL_STRING.pattern}),
]


def _computed_total(value: object) -> Decimal:
    """A total comes from the API's own arithmetic, so a request can never send one."""
    if not isinstance(value, Decimal):
        raise PydanticCustomError(
            INVALID_DECIMAL, "A total is computed by the API, never sent."
        )
    return value


# A total the API derives, such as a balance, can need more digits than one stored
# value holds. It is never refused, only written out in full.
TotalStr = Annotated[
    Decimal,
    PlainValidator(_computed_total),
    PlainSerializer(format_decimal, return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "pattern": r"^-?[0-9]+(\.[0-9]+)?$"}),
]
RateStr = Annotated[
    Decimal,
    PlainValidator(_decimal_within(STORABLE_RATE_STRING, _RATE_MESSAGE)),
    PlainSerializer(format_decimal, return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "pattern": STORABLE_RATE_STRING.pattern}),
]


def _business_date(value: object) -> date:
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not _ISO_DATE.fullmatch(value):
        raise PydanticCustomError(INVALID_DATE, _DATE_MESSAGE)
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise PydanticCustomError(INVALID_DATE, _DATE_MESSAGE) from None


Date = Annotated[date, BeforeValidator(_business_date)]

# PostgreSQL text can't hold NUL; refuse it here, not when the query is sent.
_STORABLE_TEXT: Final = r"^[^\x00]*$"

Text = Annotated[str, StringConstraints(min_length=1, pattern=_STORABLE_TEXT)]
# docs/api.md#idempotency: 1–255 printable ASCII characters.


def _in_utc(moment: datetime) -> datetime:
    if moment.utcoffset() != timedelta(0):
        raise ValueError("must be in UTC")
    return moment


# RFC 3339 in UTC, as every timestamp the API writes is.
UtcTimestamp = Annotated[AwareDatetime, AfterValidator(_in_utc)]
IdempotencyKey = Annotated[
    str, StringConstraints(min_length=1, max_length=255, pattern=r"^[\x20-\x7E]*$")
]
CurrencyCode = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
# The currency a request may name cash by, beside its asset_id. Left out of the
# dump while empty, so a key stored before it existed still matches (ADR-0013).
CashCurrency = Annotated[
    CurrencyCode | None, Field(exclude_if=lambda currency: currency is None)
]


class AccountHolder(BaseModel):
    """An account that holds units: one side of a leg, or a position."""

    model_config = ConfigDict(from_attributes=True)

    kind: Literal["account"] = "account"
    account_id: UUID


class TransitHolder(BaseModel):
    """The transfer's own holder of the units it has sent and not yet delivered."""

    model_config = ConfigDict(from_attributes=True)

    kind: Literal["transit"] = "transit"
    operation_id: UUID


Holder = Annotated[AccountHolder | TransitHolder, Field(discriminator="kind")]


class Reconciliation(BaseModel):
    """A checkpoint against the ledger's balance on its day, reported and never
    enforced: ``difference = stated − calculated``. Both are ``null`` before the
    holding's history starts."""

    model_config = ConfigDict(from_attributes=True)

    calculated: TotalStr | None
    stated: DecimalStr
    difference: TotalStr | None
    history_status: HistoryStatus

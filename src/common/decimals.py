"""Decimal strings, the wire format of money, quantities, prices and rates
(docs/api.md#conventions)."""

import re
from decimal import Decimal
from typing import LiteralString

from src.common.errors import INVALID_DECIMAL, SCALE_EXCEEDED

# An optional minus, ASCII digits, and optionally a point and more digits. Decimal()
# alone would also take exponents, NaN, Infinity, a plus sign, whitespace,
# underscores and the digits of other scripts.
DECIMAL_STRING = re.compile(r"-?[0-9]+(\.[0-9]+)?")


def _storable(integer_digits: int, decimal_places: int) -> re.Pattern[str]:
    """A decimal string that a NUMERIC column with this many digits before and
    after the point holds. Leading zeros carry no precision, so they don't count.
    OpenAPI publishes it, so a client can check a decimal before sending it, and
    JSON Schema needs it anchored."""
    return re.compile(
        rf"^-?0*[0-9]{{1,{integer_digits}}}(\.[0-9]{{1,{decimal_places}}})?$"
    )


# Money, quantities and prices are NUMERIC(38,18): 20 digits before the point and
# 18 after it. PostgreSQL would round more decimal places silently, and refuse a
# larger number with an error (docs/data-model.md#conventions).
STORABLE_DECIMAL_STRING = _storable(integer_digits=20, decimal_places=18)
# Rates are NUMERIC(12,8): 4 digits before the point and 8 after it.
STORABLE_RATE_STRING = _storable(integer_digits=4, decimal_places=8)


class InvalidDecimal(ValueError):
    """A decimal string the API doesn't accept. ``reason`` says why."""

    def __init__(self, reason: LiteralString) -> None:
        super().__init__(reason)
        self.reason: LiteralString = reason


def parse_decimal(
    text: str, storable: re.Pattern[str] = STORABLE_DECIMAL_STRING
) -> Decimal:
    """The exact value of ``text``, with the decimal places it was written with.

    Raises ``InvalidDecimal`` with ``invalid_decimal`` for anything but a plain
    decimal string, and ``scale_exceeded`` for one that needs more digits than
    its column holds: ``storable``, by default that of ``NUMERIC(38,18)``.
    """
    if not DECIMAL_STRING.fullmatch(text):
        raise InvalidDecimal(INVALID_DECIMAL)
    if not storable.fullmatch(text):
        raise InvalidDecimal(SCALE_EXCEEDED)
    return Decimal(text)


def format_decimal(value: Decimal) -> str:
    """``value`` in fixed-point notation, never with an exponent: ``Decimal("1E+2")``
    is written ``100``."""
    return f"{value:f}"

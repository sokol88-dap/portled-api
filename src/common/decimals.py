"""Decimal strings, the wire format of money, quantities, prices and rates."""

import re
from decimal import Decimal
from typing import LiteralString

from src.common.errors import INVALID_DECIMAL, SCALE_EXCEEDED

# Decimal() alone would also take exponents, NaN, "+", "_" and non-ASCII digits.
DECIMAL_STRING = re.compile(r"-?[0-9]+(\.[0-9]+)?")


def _storable(integer_digits: int, decimal_places: int) -> re.Pattern[str]:
    """Anchored for JSON Schema. Leading zeros carry no precision, so don't count."""
    return re.compile(
        rf"^-?0*[0-9]{{1,{integer_digits}}}(\.[0-9]{{1,{decimal_places}}})?$"
    )


STORABLE_DECIMAL_STRING = _storable(integer_digits=20, decimal_places=18)
STORABLE_RATE_STRING = _storable(integer_digits=4, decimal_places=8)


class InvalidDecimal(ValueError):
    def __init__(self, reason: LiteralString) -> None:
        super().__init__(reason)
        self.reason: LiteralString = reason


def parse_decimal(
    text: str, storable: re.Pattern[str] = STORABLE_DECIMAL_STRING
) -> Decimal:
    """The exact value of ``text``, keeping the decimal places it was written with."""
    if not DECIMAL_STRING.fullmatch(text):
        raise InvalidDecimal(INVALID_DECIMAL)
    if not storable.fullmatch(text):
        raise InvalidDecimal(SCALE_EXCEEDED)
    return Decimal(text)


def format_decimal(value: Decimal) -> str:
    """Fixed-point, never an exponent: ``Decimal("1E+2")`` is ``100``."""
    return f"{value:f}"

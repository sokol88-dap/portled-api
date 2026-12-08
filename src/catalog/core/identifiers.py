"""Asset identifiers in the canonical form they are stored and compared in."""

import re
from dataclasses import dataclass

# Checked before upper-casing, which maps some letters, like the long s, to ASCII.
_ISIN = re.compile(r"[A-Za-z]{2}[A-Za-z0-9]{9}[0-9]")
# A hex address's case is at most a checksum. Others, such as base58, keep theirs.
_HEX_ADDRESS = re.compile(r"0[xX][0-9a-fA-F]+")
_CURRENCY = re.compile(r"[A-Za-z]{3}")


class InvalidIsin(ValueError):
    """Not of the form ISO 6166 gives an ISIN, or its check digit doesn't match."""


def canonical_isin(value: str) -> str:
    if not _ISIN.fullmatch(value):
        raise InvalidIsin
    isin = value.upper()
    if isin[-1] != _check_digit(isin[:-1]):
        raise InvalidIsin
    return isin


def _check_digit(body: str) -> str:
    """Luhn, with each letter first written as two digits: A is 10, Z is 35."""
    digits = "".join(str(int(character, 36)) for character in body)
    total = 0
    for position, digit in enumerate(reversed(digits)):
        weighted = int(digit) * (2 if position % 2 == 0 else 1)
        total += weighted // 10 + weighted % 10
    return str(-total % 10)


def canonical_symbol(value: str) -> str:
    return value.upper()


def canonical_network(value: str) -> str:
    return value.lower()


def canonical_contract_address(value: str) -> str:
    return value.lower() if _HEX_ADDRESS.fullmatch(value) else value


@dataclass(frozen=True, slots=True)
class SearchForms:
    """``isin`` and ``currency`` are ``None`` when the value can't be one."""

    isin: str | None
    ticker: str
    contract_address: str
    currency: str | None


def search_forms(value: str) -> SearchForms:
    """Each identifier kind is compared only in its own canonical form."""
    try:
        isin: str | None = canonical_isin(value)
    except InvalidIsin:
        isin = None
    return SearchForms(
        isin=isin,
        ticker=canonical_symbol(value),
        contract_address=canonical_contract_address(value),
        currency=value.upper() if _CURRENCY.fullmatch(value) else None,
    )

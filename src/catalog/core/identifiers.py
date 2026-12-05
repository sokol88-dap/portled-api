"""Asset identifiers in the canonical form they are compared in
(docs/data-model.md#catalog).

One security has one asset, whichever broker's statement names it, so an
identifier is stored in one form however it was written. An asset's display name
is never compared.
"""

import re
from dataclasses import dataclass

# ISO 6166: a country code, nine letters or digits, and a check digit, in ASCII.
# The form is checked before the case changes: upper case maps some other letters,
# such as the long s, to ASCII ones.
_ISIN = re.compile(r"[A-Za-z]{2}[A-Za-z0-9]{9}[0-9]")
# A hexadecimal address, as on Ethereum, whose letter case is at most a checksum,
# even in its prefix. Other addresses, such as base58 ones, are case-sensitive.
_HEX_ADDRESS = re.compile(r"0[xX][0-9a-fA-F]+")
# An ISO 4217 code, in ASCII letters of either case.
_CURRENCY = re.compile(r"[A-Za-z]{3}")


class InvalidIsin(ValueError):
    """Not of the form ISO 6166 gives an ISIN, or its check digit doesn't match."""


def canonical_isin(value: str) -> str:
    """``value`` in upper case, once its form and its check digit are verified."""
    if not _ISIN.fullmatch(value):
        raise InvalidIsin
    isin = value.upper()
    if isin[-1] != _check_digit(isin[:-1]):
        raise InvalidIsin
    return isin


def _check_digit(body: str) -> str:
    """The Luhn check digit of ``body``, with each letter written as two digits
    first: A is 10, and Z is 35."""
    digits = "".join(str(int(character, 36)) for character in body)
    total = 0
    for position, digit in enumerate(reversed(digits)):
        weighted = int(digit) * (2 if position % 2 == 0 else 1)
        total += weighted // 10 + weighted % 10
    return str(-total % 10)


def canonical_symbol(value: str) -> str:
    """A ticker or an exchange's code, whose case carries no meaning, in upper
    case."""
    return value.upper()


def canonical_network(value: str) -> str:
    """A blockchain network's name in lower case."""
    return value.lower()


def canonical_contract_address(value: str) -> str:
    """A hexadecimal address in lower case. Any other address is kept as it is."""
    return value.lower() if _HEX_ADDRESS.fullmatch(value) else value


@dataclass(frozen=True, slots=True)
class SearchForms:
    """A searched value in the canonical form of each kind of identifier, and
    of a fiat asset's currency code. ``isin`` and ``currency`` are ``None`` when
    the value can't be one, as an ISIN or a code that registration refuses."""

    isin: str | None
    ticker: str
    contract_address: str
    currency: str | None


def search_forms(value: str) -> SearchForms:
    """The forms ``value`` takes as each kind of identifier, for a search that
    doesn't say which kind it means. Each kind is compared only in its own form,
    so a case-sensitive address never matches another in upper case, and a
    value that registration would refuse as an ISIN finds no ISIN."""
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

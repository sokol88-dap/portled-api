"""Reading amounts, dates and currencies in a document's text with the document's
own conventions, which the extractor reports in its carry context
(docs/import-pipeline.md#validation-checks).

Nothing here guesses. Text that the conventions can't read one way only gives no
value: "1.234" where a point separates both decimals and thousands, or a date with
a two-digit year. A sign the convention doesn't declare, or a malformed one, such
as "- 45.50" or "(45.50", leaves the amount's sign unclear rather than positive.
A sign apart from its number, behind spaces, a currency's symbol or its code,
such as "-₾45.50" or "(45.50 GEL)", is unclear too, and belongs to the reading.
Each reading keeps where it stands in the text, its signs included, so a check can
tell whether an excerpt holds it whole. Values are exact: no step rounds.
"""

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import cache
from typing import Final

from src.imports.core.results import DateConvention, NumberConvention

# A digit next to one of these continues another number, a date, a time or a
# range, never the amount.
_JOINERS: Final = r".,/:\-"
_MINUS: Final = "-\u2212"
# Marks that group a number's thousands, which no amount starts or ends beside.
_APOSTROPHES: Final = "'\u2019\u02bc"
# No amount starts right after a sign it couldn't take as its own, or a mark
# that groups or continues another number: it would be part of that token.
_BEFORE: Final = rf"(?<![\w{_JOINERS}{re.escape(_MINUS + '+(' + _APOSTROPHES)}])"
_AFTER: Final = rf"(?!\w|[{_JOINERS}{_APOSTROPHES}]\d)"
# A space separating thousands may be printed as a no-break or a narrow one.
_SPACES: Final = " \u00a0\u202f"
# Symbols that only one currency uses.
_OWN_SYMBOLS: Final = {"€": "EUR", "₾": "GEL", "₽": "RUB", "₴": "UAH", "₸": "KZT"}
# "kr", which the Nordic kronor and kroner all write. Any currency symbol but the
# ones above is ambiguous too: "$" for any dollar, "¥" for the yen and the yuan,
# and one this module doesn't know as one currency's, such as "£" or "₹".
_NORDIC: Final = re.compile(r"\bkr\b", re.IGNORECASE)
# A number grouped in thousands by any separator: if the convention reads it as
# one amount, it is that amount, and otherwise no part of it is one.
_GROUPED: Final = re.compile(
    rf"(?<![\w.,{_APOSTROPHES}])\d{{1,3}}(?:[{_APOSTROPHES}.,\s]\d{{3}})+"
    r"(?:[.,]\d+)?(?![\w])"
)
_CODE: Final = re.compile(r"(?<![A-Za-z])[A-Z]{3}(?![A-Za-z])")
# The ISO 4217 codes of the repository's currencies,
# src/migrations/data/iso4217_currencies.csv, which a unit test keeps alike. Three
# capitals that aren't one, such as "ATM", name no currency.
_ISO_4217_CODES: Final = """
AED AFN ALL AMD AOA ARS AUD AWG AZN BAM BBD BDT BHD BIF BMD BND BOB BOV BRL
BSD BTN BWP BYN BZD CAD CDF CHE CHF CHW CLF CLP CNY COP COU CRC CUP CVE CZK
DJF DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD
HNL HTG HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD
KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK
MXN MXV MYR MZN NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR
RON RSD RUB RWF SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SVC SYP SZL
THB TJS TMT TND TOP TRY TTD TWD TZS UAH UGX USD USN UYI UYU UYW UZS VED VES
VND VUV WST XAD XAF XAG XAU XBA XBB XBC XBD XCD XCG XDR XOF XPD XPF XPT XSU
XTS XUA XXX YER ZAR ZMW ZWG
"""
ISO_4217: Final = frozenset(_ISO_4217_CODES.split())


@dataclass(frozen=True, slots=True)
class AmountReading:
    """An amount at ``text[start:end]``, its sign markers included. ``negative`` is
    ``None`` when its sign is unclear."""

    start: int
    end: int
    magnitude: Decimal
    negative: bool | None

    @property
    def signed(self) -> Decimal | None:
        if self.negative is None:
            return None
        return self.magnitude.copy_negate() if self.negative else self.magnitude


@dataclass(frozen=True, slots=True)
class DateReading:
    start: int
    end: int
    day: date


def amounts_in(
    text: str, numbers: NumberConvention, dates: DateConvention
) -> list[AmountReading]:
    """Every amount in ``text``, in order. A date of the document's convention,
    such as 20261112 in a YMD document without separators, is no amount."""
    found = _numbers(text, numbers, dates)
    unread = _unread(text, found)
    return [
        _reading(number, numbers, text)
        for number in found
        if not any(_overlap(number.span(), span) for span in unread)
    ]


def unread_numbers(
    text: str, numbers: NumberConvention, dates: DateConvention
) -> list[tuple[int, int]]:
    """Where ``text`` holds a number grouped in thousands in a way the convention
    doesn't read as one amount, such as "1'234.50" or "1 234.50" in a document
    that groups with commas: an excerpt cutting into one cuts a number."""
    return _unread(text, _numbers(text, numbers, dates))


def _numbers(
    text: str, numbers: NumberConvention, dates: DateConvention
) -> list[re.Match[str]]:
    pattern = _amount_pattern(numbers.decimal_separator, numbers.thousands_separator)
    if pattern is None:
        return []
    taken = dates_in(text, dates)
    return [
        found
        for found in pattern.finditer(text)
        if not any(_overlap(found.span(), (day.start, day.end)) for day in taken)
    ]


def _unread(text: str, found: Sequence[re.Match[str]]) -> list[tuple[int, int]]:
    read = {number.span("number") for number in found}
    return [
        grouped.span()
        for grouped in _GROUPED.finditer(text)
        if grouped.span() not in read
    ]


def _overlap(first: tuple[int, int], second: tuple[int, int]) -> bool:
    return first[0] < second[1] and second[0] < first[1]


def dates_in(text: str, convention: DateConvention) -> list[DateReading]:
    """Every real date in ``text``, in order, written in the convention's order and
    with its separator, with a four-digit year. A two-digit year names no
    century."""
    found: list[DateReading] = []
    for match in _date_pattern(convention.order, convention.separator).finditer(text):
        try:
            day = date(int(match["year"]), int(match["month"]), int(match["day"]))
        except ValueError:
            continue
        found.append(DateReading(match.start(), match.end(), day))
    return found


def names_currency(text: str, code: str) -> bool:
    """Whether ``text`` names the currency ``code``, by its code or by a symbol only
    it uses. A code of no ISO 4217 currency is never named."""
    if code not in ISO_4217:
        return False
    if re.search(rf"(?<![A-Za-z]){re.escape(code)}(?![A-Za-z])", text):
        return True
    return any(
        symbol in text for symbol, named in _OWN_SYMBOLS.items() if named == code
    )


def currencies_named(text: str) -> set[str]:
    """The ISO 4217 currencies ``text`` names by their codes or their own symbols."""
    codes = {code for code in _CODE.findall(text) if code in ISO_4217}
    return codes | {named for symbol, named in _OWN_SYMBOLS.items() if symbol in text}


def has_ambiguous_currency_symbol(text: str) -> bool:
    return _NORDIC.search(text) is not None or any(
        unicodedata.category(character) == "Sc" and character not in _OWN_SYMBOLS
        for character in text
    )


@cache
def _amount_pattern(decimal: str, thousands: str | None) -> re.Pattern[str] | None:
    if thousands == decimal:
        return None
    if thousands is None:
        integer = r"\d+"
    else:
        separator = f"[{_SPACES}]" if thousands == " " else re.escape(thousands)
        integer = rf"(?:\d{{1,3}}(?:{separator}\d{{3}})+|\d+)"
    return re.compile(
        rf"{_BEFORE}(?P<lead>[{_MINUS}(+])?"
        rf"(?P<number>{integer}(?:{re.escape(decimal)}\d+)?)"
        rf"(?P<trail>[{_MINUS})])?{_AFTER}"
    )


def _reading(
    found: re.Match[str], numbers: NumberConvention, text: str
) -> AmountReading:
    digits = found["number"]
    thousands = numbers.thousands_separator
    for separator in _SPACES if thousands == " " else thousands or "":
        digits = digits.replace(separator, "")
    magnitude = Decimal(digits.replace(numbers.decimal_separator, "."))
    start, end = found.start(), found.end()
    lead = None if found["lead"] is not None else _detached_lead(text, start)
    trail = None if found["trail"] is not None else _detached_trail(text, end)
    if lead is not None or trail is not None:
        return AmountReading(
            start if lead is None else lead,
            end if trail is None else trail,
            magnitude,
            None,
        )
    return AmountReading(start, end, magnitude, _negative(found, numbers))


def _detached_lead(text: str, start: int) -> int | None:
    """Where a minus or a parenthesis apart from the number at ``start`` stands,
    behind spaces, currency symbols or codes, however many: only those are
    skipped, so each gap is read once."""
    position = start
    while position > 0:
        if _gap_at(text, position - 1):
            position -= 1
        elif _code_at(text, position - 3):
            position -= 3
        else:
            break
    if position < start and position > 0 and text[position - 1] in f"{_MINUS}(":
        return position - 1
    return None


def _detached_trail(text: str, end: int) -> int | None:
    """Where a minus or a parenthesis apart from the number ending at ``end``
    stands, past what ``_detached_lead`` skips. The end of its reading."""
    position = end
    while position < len(text):
        if _gap_at(text, position):
            position += 1
        elif _code_at(text, position):
            position += 3
        else:
            break
    if end < position < len(text) and text[position] in f"{_MINUS})":
        return position + 1
    return None


def _gap_at(text: str, position: int) -> bool:
    character = text[position]
    return character.isspace() or unicodedata.category(character) == "Sc"


def _code_at(text: str, position: int) -> bool:
    """Whether a currency's code, three capitals and no more letters, starts at
    ``position``."""
    if position < 0 or position + 3 > len(text):
        return False
    code = text[position : position + 3]
    before = text[position - 1] if position > 0 else ""
    after = text[position + 3] if position + 3 < len(text) else ""
    return (
        code.isascii()
        and code.isupper()
        and code.isalpha()
        and not before.isalpha()
        and not after.isalpha()
    )


def _negative(found: re.Match[str], numbers: NumberConvention) -> bool | None:
    """True only for the one marker the convention declares. Any other marker, or
    a parenthesis without its pair, is unclear."""
    lead, trail = found["lead"] or "", found["trail"] or ""
    markers: list[str] = []
    if lead and lead in _MINUS:
        markers.append("minus_sign")
    if (lead == "(") != (trail == ")"):
        markers.append("unmatched_parenthesis")
    elif lead == "(":
        markers.append("parentheses")
    if trail and trail in _MINUS:
        markers.append("trailing_minus")
    if not markers:
        return False
    if lead != "+" and markers == [numbers.negative_style]:
        return True
    return None


@cache
def _date_pattern(order: str, separator: str | None) -> re.Pattern[str]:
    escaped = re.escape(separator or "")
    # Without a separator, only two digits each tell a day and a month apart.
    day = month = r"\d{1,2}" if escaped else r"\d{2}"
    parts = {
        "DMY": (f"(?P<day>{day})", f"(?P<month>{month})", r"(?P<year>\d{4})"),
        "MDY": (f"(?P<month>{month})", f"(?P<day>{day})", r"(?P<year>\d{4})"),
        "YMD": (r"(?P<year>\d{4})", f"(?P<month>{month})", f"(?P<day>{day})"),
    }[order]
    return re.compile(rf"(?<![\w{_JOINERS}]){escaped.join(parts)}{_AFTER}")

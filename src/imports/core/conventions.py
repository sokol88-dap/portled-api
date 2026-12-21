"""Reading amounts, dates and currencies in a document's text with the document's
own conventions, which the extractor reports in its carry context
(docs/import-pipeline.md#validation-checks).

Nothing here guesses. Text that the conventions can't read one way only gives no
value: "1.234" where a point separates both decimals and thousands, or a date with
a two-digit year. A sign the convention doesn't declare, or a malformed one, such
as "- 45.50", "(45.50" or any dash but the minus, such as "–45.50" with an en
dash, leaves the amount's sign unclear rather than positive. Digits behind a run
of spaces are part of the number, as in "-1  234.50", which gives no amount.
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
# Signs no convention declares: plus-minus, minus-plus, and the superscript,
# subscript, full-width and heavy forms of plus and minus.
_OTHER_SIGNS: Final = (
    "\u00b1\u2213\u207a\u207b\u208a\u208b\ufb29\ufe62\uff0b\u2795\u2796"
)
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
# A run of digits joined by marks that group or separate them: points, commas,
# apostrophes, or runs of horizontal spaces of any kind. Each number in it, which
# ends with its decimal part, must be one the convention reads whole, or no part
# of the run is an amount.
_HORIZONTAL: Final = re.compile(r"[^\S\n\r\f\v]+")
# A run starts wherever its first digit stands, after a letter too, as in
# "GEL1  234.50": whether an amount could start there doesn't matter.
_RUN: Final = re.compile(
    rf"(?<![\d.,{_APOSTROPHES}])\d+"
    rf"(?:(?:[{_APOSTROPHES}.,]|{_HORIZONTAL.pattern})\d+)+"
)
# Stands in for a date's characters, which join no run.
_NO_DIGIT: Final = "\x00"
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
    unread = _unread(text, found, numbers, dates)
    return [
        _reading(number, numbers, text)
        for number in found
        if not any(_overlap(number.span(), span) for span in unread)
    ]


def unread_numbers(
    text: str, numbers: NumberConvention, dates: DateConvention
) -> list[tuple[int, int]]:
    """Where ``text`` holds a run of digits the convention doesn't read as its
    amounts, such as "1'234.50" or "1 234.50" in a document that groups with
    commas: an excerpt cutting into one cuts a number."""
    return _unread(text, _numbers(text, numbers, dates), numbers, dates)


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


def _unread(
    text: str,
    found: Sequence[re.Match[str]],
    numbers: NumberConvention,
    dates: DateConvention,
) -> list[tuple[int, int]]:
    """Each run the convention doesn't read whole, number by number, in the text
    outside its dates: a date such as 20261112 joins no run, and one after it
    starts afresh."""
    masked = list(text)
    for day in dates_in(text, dates):
        masked[day.start : day.end] = _NO_DIGIT * (day.end - day.start)
    outside = "".join(masked)
    read = {number.span("number") for number in found}
    return [
        run.span()
        for run in _RUN.finditer(outside)
        if not all(
            piece in read for piece in _pieces(outside, run, numbers.decimal_separator)
        )
    ]


def _pieces(text: str, run: re.Match[str], decimal: str) -> list[tuple[int, int]]:
    """The numbers of a run: a decimal part ends one, and spaces after it start
    the next."""
    ending = _decimal_ending(decimal)
    pieces: list[tuple[int, int]] = []
    start = run.start()
    for gap in _HORIZONTAL.finditer(text, run.start(), run.end()):
        if ending.search(text, start, gap.start()):
            pieces.append((start, gap.start()))
            start = gap.end()
    pieces.append((start, run.end()))
    return pieces


@cache
def _decimal_ending(decimal: str) -> re.Pattern[str]:
    return re.compile(rf"{re.escape(decimal)}\d+\Z")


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
    # A sign beyond the one the number takes, as in "–+45.50", is unclear too.
    lead = _detached_lead(text, start)
    trail = _detached_trail(text, end)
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
    behind spaces, currency symbols or codes, however many, or a dash that is no
    minus, next to it or apart: only those are skipped, so each gap is read
    once."""
    position = start
    while position > 0:
        if _gap_at(text, position - 1):
            position -= 1
        elif _code_at(text, position - 3):
            position -= 3
        else:
            break
    if position > 0 and _unclear_sign(text[position - 1], "(", apart=position < start):
        return position - 1
    return None


def _detached_trail(text: str, end: int) -> int | None:
    """Where a minus or a parenthesis apart from the number ending at ``end``
    stands, or a dash that is no minus, past what ``_detached_lead`` skips. The
    end of its reading."""
    position = end
    while position < len(text):
        if _gap_at(text, position):
            position += 1
        elif _code_at(text, position):
            position += 3
        else:
            break
    if position < len(text) and _unclear_sign(
        text[position], ")", apart=end < position
    ):
        return position + 1
    return None


def _unclear_sign(character: str, parenthesis: str, *, apart: bool) -> bool:
    """Whether ``character`` is a sign the number can't take as its own: a minus,
    a plus or the ``parenthesis`` on its side ``apart`` from it, or any dash but
    the minus, or another sign such as "±", wherever it stands."""
    if character in f"{_MINUS}+" or character == parenthesis:
        return apart
    return character in _OTHER_SIGNS or unicodedata.category(character) == "Pd"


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

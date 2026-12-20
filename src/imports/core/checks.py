"""The API's checks of one draft item against its stored evidence, and the issues
they raise, beside the extractor's as it reported them
(docs/import-pipeline.md#validation-checks).

The checks read only the item, each of its citations as the extractor sent it,
the fragments those cite, with their cells, and the conventions of the chunk
that sent each fragment. A
citation supports only the fields it names, and only with an excerpt its fragment
holds word for word, cutting no word, number or date. The checks never rely on
the extractor's verdicts: an issue it reported is kept, and every check runs as
well. Amounts are compared exactly, and never summed here.
"""

import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, localcontext
from enum import StrEnum
from typing import Final

from pydantic import BaseModel, ConfigDict

from src.common.decimals import (
    DECIMAL_STRING,
    LEDGER_CONTEXT,
    STORABLE_DECIMAL_STRING,
)
from src.common.errors import SCALE_EXCEEDED
from src.imports.core.conventions import (
    ISO_4217,
    AmountReading,
    DateReading,
    amounts_in,
    currencies_named,
    dates_in,
    has_ambiguous_currency_symbol,
    names_currency,
    unread_numbers,
)
from src.imports.core.results import (
    CarryContext,
    Cell,
    DateConvention,
    DraftAccount,
    DraftItem,
    DraftSection,
    ExtractorIssue,
    Fragment,
    NumberConvention,
)


class Severity(StrEnum):
    """A blocking issue prevents a clear decision on its item. A warning doesn't."""

    BLOCKING = "blocking"
    WARNING = "warning"


class IssueSource(StrEnum):
    API = "api"
    EXTRACTOR = "extractor"


class IssueCode(StrEnum):
    AMOUNT_NOT_IN_EXCERPT = "amount_not_in_excerpt"
    DATE_NOT_IN_EXCERPT = "date_not_in_excerpt"
    CURRENCY_AMBIGUOUS = "currency_ambiguous"
    CURRENCY_NOT_IN_EXCERPT = "currency_not_in_excerpt"
    SIGN_MISMATCH = "sign_mismatch"
    CLASSIFICATION_UNVERIFIED = "classification_unverified"
    FEE_MISMATCH = "fee_mismatch"
    RECONCILIATION_DISCREPANCY = "reconciliation_discrepancy"
    RECONCILIATION_INSUFFICIENT_DATA = "reconciliation_insufficient_data"
    EVIDENCE_MISSING = "evidence_missing"
    ACCOUNT_UNMAPPED = "account_unmapped"
    OCR_CORRECTION_UNCONFIRMED = "ocr_correction_unconfirmed"
    MODEL_RETRY_EXHAUSTED = "model_retry_exhausted"
    AMBIGUOUS_LAYOUT = "ambiguous_layout"


SEVERITIES: Final[Mapping[IssueCode, Severity]] = {
    IssueCode.AMOUNT_NOT_IN_EXCERPT: Severity.BLOCKING,
    IssueCode.DATE_NOT_IN_EXCERPT: Severity.BLOCKING,
    IssueCode.CURRENCY_AMBIGUOUS: Severity.BLOCKING,
    IssueCode.CURRENCY_NOT_IN_EXCERPT: Severity.WARNING,
    IssueCode.SIGN_MISMATCH: Severity.BLOCKING,
    IssueCode.CLASSIFICATION_UNVERIFIED: Severity.WARNING,
    IssueCode.FEE_MISMATCH: Severity.BLOCKING,
    IssueCode.RECONCILIATION_DISCREPANCY: Severity.BLOCKING,
    IssueCode.RECONCILIATION_INSUFFICIENT_DATA: Severity.WARNING,
    IssueCode.EVIDENCE_MISSING: Severity.BLOCKING,
    # Until the owner maps the account at review.
    IssueCode.ACCOUNT_UNMAPPED: Severity.BLOCKING,
    IssueCode.OCR_CORRECTION_UNCONFIRMED: Severity.BLOCKING,
    IssueCode.MODEL_RETRY_EXHAUSTED: Severity.BLOCKING,
    IssueCode.AMBIGUOUS_LAYOUT: Severity.WARNING,
}
# The fields an item can't be decided on without evidence for.
_MATERIAL_FIELDS: Final = (
    "type",
    "booked_on",
    "value_on",
    "document_date",
    "amount",
    "currency",
    "terms",
)
# The fields whose evidence counts only with an excerpt a fragment holds.
_NEEDING_EXCERPTS: Final = frozenset({"type", "currency", "terms"})
_DATE_FIELDS: Final = ("booked_on", "value_on", "document_date")
# The columns that may hold each value, by what their chunk declares them to mean.
_AMOUNT_COLUMNS: Final[Mapping[str, frozenset[str]]] = {
    "operation": frozenset({"amount", "debit", "credit"}),
    "balance_snapshot": frozenset({"amount", "balance"}),
}
_ANY_AMOUNT_COLUMN: Final = frozenset({"amount", "debit", "credit", "balance"})
_DATE_COLUMNS: Final[Mapping[str, frozenset[str]]] = {
    "booked_on": frozenset({"booked_on"}),
    "value_on": frozenset({"value_on"}),
    "document_date": frozenset({"booked_on", "value_on", "other"}),
}
_CURRENCY_COLUMNS: Final = frozenset({"currency", *_ANY_AMOUNT_COLUMN})
# A percent sign written after a rate, and a digit that starts a number.
_PERCENT: Final = re.compile(r"\s*%")
_DIGIT: Final = re.compile(r"\d")
# A cell's coordinates, such as "AB12".
_CELL: Final = re.compile(r"(?P<column>[A-Z]{1,3})(?P<row>[0-9]{1,7})")


def _words(english: Sequence[str], russian_stems: Sequence[str]) -> re.Pattern[str]:
    """English words whole, with the inflections listed; Russian by their stems,
    whose endings vary too much to list."""
    return re.compile(
        rf"\b(?:{'|'.join(english)})\b|\b(?:{'|'.join(russian_stems)})",
        re.IGNORECASE,
    )


# The words that name a type. A type without words of its own, such as cash_out,
# must not have another type's.
_TYPE_WORDS: Final[Mapping[str, re.Pattern[str]]] = {
    "interest": _words(("interest",), ("процент",)),
    "dividend": _words(("dividend", "dividends"), ("дивиденд",)),
    "fee": _words(("fee", "fees", "commission", "commissions"), ("комисси",)),
    "tax_withheld": _words(("tax", "taxes", "withholding", "withheld"), ("налог",)),
    "transfer": _words(("transfer", "transfers", "transferred"), ("перевод",)),
    "fx": _words(
        ("exchange", "exchanged", "conversion"), ("обмен", "конверс", "конвертац")
    ),
    "buy": _words(("buy", "bought"), ("покупк",)),
    "sell": _words(("sell", "sold"), ("продаж",)),
}
_COLUMN_DIRECTIONS: Final = {"debit": "out", "credit": "in"}
# How a reader writes a cell's stored number: a point, no thousands separator.
_CELL_NUMBERS: Final = NumberConvention(
    decimal_separator=".", thousands_separator=None, negative_style="minus_sign"
)
# How a reader writes a date cell's stored value.
_ISO_DATES: Final = DateConvention(order="YMD", separator="-")
_CELL_SEPARATOR: Final = " | "
# The currency of a fee its evidence can't settle: it matches no component.
_UNCLEAR_CURRENCY: Final = ""
# A currency written right after a fee's amount: a code, or a symbol.
_CLAUSE_CURRENCY: Final = re.compile(r"\s*(?:[A-Z]{3}(?![A-Za-z])|[^\w\s|.,])")


class ItemIssue(BaseModel):
    """An issue on a draft item, as ``draft_items.issues`` stores it."""

    model_config = ConfigDict(frozen=True)

    code: IssueCode
    severity: Severity
    source: IssueSource
    fields: tuple[str, ...] = ()
    detail_code: str | None = None
    detail: dict[str, str] | None = None


def api_issue(
    code: IssueCode,
    fields: tuple[str, ...] = (),
    detail: dict[str, str] | None = None,
) -> ItemIssue:
    return ItemIssue(
        code=code,
        severity=SEVERITIES[code],
        source=IssueSource.API,
        fields=fields,
        detail=detail,
    )


def _reported(issue: ExtractorIssue) -> ItemIssue:
    """The extractor's issue, as it came, with the severity of its code."""
    code = IssueCode(issue.code)
    return ItemIssue(
        code=code,
        severity=SEVERITIES[code],
        source=IssueSource.EXTRACTOR,
        fields=tuple(issue.fields),
        detail_code=issue.detail_code,
    )


@dataclass(frozen=True, slots=True)
class DraftContext:
    """What the checks of every item of an attempt read: the merged sections and
    accounts, the account refs mapped to one of the owner's accounts, and whether
    the document is a spreadsheet, whose cells keep their stored values."""

    sections: Mapping[str, DraftSection]
    accounts: Mapping[str, DraftAccount]
    mapped_refs: frozenset[str]
    spreadsheet: bool


@dataclass(frozen=True, slots=True)
class Cited:
    """A fragment an item cites, with the conventions of the chunk that sent it.
    It is always read with those, whichever chunk's item cites it."""

    fragment: Fragment
    carry: CarryContext


@dataclass(frozen=True, slots=True)
class Counted:
    """What reconciliation may count of an item: its amount signed as its
    direction and its evidence agree, and its currency, if its evidence and its
    context support it. ``None`` for either it can't."""

    signed: Decimal | None
    currency: str | None


@dataclass(frozen=True, slots=True)
class _Part:
    """One part of a fragment's text between its " | " separators, with its column
    and, in a spreadsheet, the cell stored there, if any. Both are ``None`` when
    the parts can't be placed in the row."""

    start: int
    end: int
    column: str | None
    cell: Cell | None


@dataclass(frozen=True, slots=True)
class _Fee:
    """A fee a fragment states: the first number after a word for a fee, in its
    part or the next, that is no date. Its clause runs from the word to the
    number and a currency written right after it. ``reading`` is ``None`` when the
    convention can't read the number: it then matches no component."""

    word_start: int
    clause_end: int
    reading: AmountReading | None


@dataclass(frozen=True, slots=True)
class _Source:
    """A cited fragment, read once with the conventions of the chunk that sent
    it. ``unread`` holds the numbers its convention can't read."""

    fragment: Fragment
    carry: CarryContext
    spreadsheet: bool
    amounts: tuple[AmountReading, ...]
    dates: tuple[DateReading, ...]
    unread: tuple[tuple[int, int], ...]
    parts: tuple[_Part, ...]
    fees: tuple[_Fee, ...]

    def part_of(self, position: int) -> _Part:
        """The part a reading or a word at ``position`` stands in. None stands in a
        separator, which holds neither."""
        return next(p for p in self.parts if p.start <= position < p.end)

    def meanings(self, part: _Part) -> frozenset[str] | None:
        """What the chunk declares the part's column means. ``None`` when it
        declares no column, or the part has none."""
        column = part.column
        if column is None or not self.carry.column_meanings:
            return None
        return frozenset(
            declared.meaning
            for declared in self.carry.column_meanings
            if declared.column == column
        )

    def fits(self, part: _Part, allowed: frozenset[str]) -> bool:
        """Whether a value in the part stands in a column that may hold it: one the
        chunk declares only as one of ``allowed``, or declares nothing of."""
        meanings = self.meanings(part)
        return not meanings or meanings <= allowed

    def is_fee(self, reading: AmountReading) -> bool:
        return any(fee.reading == reading for fee in self.fees)

    def without_fees(self, start: int, end: int) -> str:
        """The text from ``start`` to ``end``, each fee's clause blanked out: what
        it says of a fee is not said of the amount."""
        text = list(self.fragment.text[start:end])
        for fee in self.fees:
            for position in range(max(fee.word_start, start), min(fee.clause_end, end)):
                text[position - start] = " "
        return "".join(text)

    def shows_as_stored(self, reading: AmountReading) -> bool:
        """Whether the cell a spreadsheet shows the reading in stores it, sign and
        all. In a debit or credit column, the cell stores the unsigned amount it
        shows. A spreadsheet's part without a cell stores nothing. Text that is no
        spreadsheet's stores what it shows."""
        if not (self.spreadsheet or self.fragment.cells):
            return True
        cell = self.part_of(reading.start).cell
        stored = None if cell is None else _cell_number(cell)
        return stored is not None and reading.signed == stored


@dataclass(frozen=True, slots=True)
class _Span:
    """Where an excerpt stands whole in its fragment's text."""

    source: _Source
    start: int
    end: int

    @property
    def text(self) -> str:
        return self.source.fragment.text[self.start : self.end]

    def holds(self, start: int, end: int) -> bool:
        return self.start <= start and end <= self.end

    def amounts(self) -> list[AmountReading]:
        return [r for r in self.source.amounts if self.holds(r.start, r.end)]

    def dates(self) -> list[DateReading]:
        return [r for r in self.source.dates if self.holds(r.start, r.end)]

    def parts(self) -> list[_Part]:
        return [p for p in self.source.parts if self.holds(p.start, p.end)]


@dataclass(frozen=True, slots=True)
class _Cite:
    """One citation as the extractor sent it: the fields it supports, and where its
    excerpt stands whole in the fragments it cites. None, if nowhere."""

    fields: tuple[str, ...]
    spans: tuple[_Span, ...]


@dataclass(frozen=True, slots=True)
class _Evidence:
    """An item with its citations."""

    item: DraftItem
    cites: tuple[_Cite, ...]

    def cites_of(self, *fields: str) -> list[_Cite]:
        return [c for c in self.cites if any(name in c.fields for name in fields)]

    def spans_of(self, *fields: str) -> list[_Span]:
        return [span for cite in self.cites_of(*fields) for span in cite.spans]

    def showing(
        self, magnitude: Decimal, *fields: str
    ) -> list[tuple[_Span, AmountReading]]:
        """Each reading of the amount in the excerpts citing ``fields``, in a column
        that may hold the item's amount. A fee's amount is the amount's only for a
        fee item."""
        allowed = _AMOUNT_COLUMNS.get(self.item.kind, _ANY_AMOUNT_COLUMN)
        return [
            (span, reading)
            for span in self.spans_of(*fields)
            for reading in span.amounts()
            if reading.magnitude == magnitude
            and span.source.fits(span.source.part_of(reading.start), allowed)
            and (self.item.type == "fee" or not span.source.is_fee(reading))
        ]

    def text_of(self, source: _Source, start: int, end: int) -> str:
        """What the evidence says of the item itself: for any item but a fee, the
        text without its fees."""
        if self.item.type == "fee":
            return source.fragment.text[start:end]
        return source.without_fees(start, end)

    def currency_texts(self) -> list[str]:
        """The text of each part of the excerpts citing the currency that may hold
        the item's currency, without its fees."""
        texts: list[str] = []
        for span in self.spans_of("currency"):
            source = span.source
            for part in source.parts:
                start, end = max(part.start, span.start), min(part.end, span.end)
                if start < end and source.fits(part, _CURRENCY_COLUMNS):
                    texts.append(self.text_of(source, start, end))
                    # What a spreadsheet's cell there stores is said as well.
                    if part.cell is not None:
                        texts.append(part.cell.value)
        return texts


@dataclass(frozen=True, slots=True)
class _Checked:
    evidence: _Evidence
    draft: DraftContext

    @property
    def item(self) -> DraftItem:
        return self.evidence.item

    def context_currency(self) -> str | None:
        """The currency of the item's section, or else of its account."""
        section = self.draft.sections.get(self.item.section_ref or "")
        if section is not None and section.currency is not None:
            return section.currency
        account = self.draft.accounts.get(self.item.account_ref or "")
        return None if account is None else account.currency


def check_item(
    item: DraftItem, cited: Mapping[str, Cited], draft: DraftContext
) -> list[ItemIssue]:
    """The extractor's issues on the item, then the API's. ``cited`` holds every
    fragment the item cites."""
    checked = _Checked(_evidence(item, cited, spreadsheet=draft.spreadsheet), draft)
    return [
        *(_reported(issue) for issue in item.extractor_issues),
        *(issue for check in _CHECKS for issue in check(checked)),
    ]


def counted(
    item: DraftItem, cited: Mapping[str, Cited], draft: DraftContext
) -> Counted:
    """What reconciliation may count of the item, by the checks it is checked
    with: its amount, only if the excerpts citing it support it, they show
    exactly the one sign its direction or its balance states, and a ledger
    column could hold it;
    and its currency, only if nothing in its evidence or its context contradicts
    it, and either shows it."""
    checked = _Checked(_evidence(item, cited, spreadsheet=draft.spreadsheet), draft)
    amount = _storable_amount(item)
    signed = None
    if (
        item.kind in ("operation", "balance_snapshot")
        and amount is not None
        and _amount_supported(checked.evidence, amount)
    ):
        signed = _signing(checked.evidence, amount).signed
    currency = item.currency if _currency_reading(checked).counts else None
    return Counted(signed, currency)


def _storable_amount(item: DraftItem) -> Decimal | None:
    """The amount, exactly, if NUMERIC(38,18) holds it unrounded. Nothing larger, or
    with more places, is ever compared by sign or summed, so no sum overflows or
    rounds."""
    return _storable(item.amount)


def _storable(written: str | None) -> Decimal | None:
    if written is None or not STORABLE_DECIMAL_STRING.fullmatch(written):
        return None
    return Decimal(written)


def _evidence(
    item: DraftItem, cited: Mapping[str, Cited], *, spreadsheet: bool
) -> _Evidence:
    sources = {
        ref: _source(cited[ref], spreadsheet=spreadsheet)
        for ref in {ref for cite in item.evidence for ref in cite.fragment_refs}
    }
    return _Evidence(
        item,
        tuple(
            _Cite(
                tuple(cite.fields),
                tuple(
                    span
                    for ref in cite.fragment_refs
                    for span in _spans(sources[ref], cite.excerpt)
                ),
            )
            for cite in item.evidence
        ),
    )


def _source(cited: Cited, *, spreadsheet: bool) -> _Source:
    fragment, carry = cited.fragment, cited.carry
    numbers, dates = carry.number_convention, carry.date_convention
    parts = _parts(fragment)
    read_dates = dates_in(fragment.text, dates)
    amounts = amounts_in(fragment.text, numbers, dates)
    readable = numbers.decimal_separator != numbers.thousands_separator
    if fragment.cells and readable:
        amounts = sorted(
            [*amounts, *_stored_as_written(fragment, parts, amounts, carry)],
            key=lambda reading: reading.start,
        )
    return _Source(
        fragment,
        carry,
        spreadsheet,
        tuple(amounts),
        tuple(read_dates),
        tuple(unread_numbers(fragment.text, numbers, dates)),
        parts,
        _fees_in(fragment.text, parts, amounts, read_dates),
    )


def _stored_as_written(
    fragment: Fragment,
    parts: Sequence[_Part],
    amounts: Sequence[AmountReading],
    carry: CarryContext,
) -> list[AmountReading]:
    """The numbers a spreadsheet's text shows as a reader writes a stored number,
    in the parts the document's convention reads none in."""
    found: list[AmountReading] = []
    for part in parts:
        if any(part.start <= r.start < part.end for r in amounts):
            continue
        written = fragment.text[part.start : part.end]
        found += [
            replace(r, start=r.start + part.start, end=r.end + part.start)
            for r in amounts_in(written, _CELL_NUMBERS, carry.date_convention)
        ]
    return found


def _parts(fragment: Fragment) -> tuple[_Part, ...]:
    """The parts of the fragment's text, in their columns: a CSV's from A, a
    spreadsheet's by its cells' coordinates."""
    bounds: list[tuple[int, int]] = []
    start = 0
    for found in re.finditer(re.escape(_CELL_SEPARATOR), fragment.text):
        bounds.append((start, found.start()))
        start = found.end()
    bounds.append((start, len(fragment.text)))
    if fragment.cells:
        placed = _placed(fragment, len(bounds))
    elif fragment.kind == "rows":
        placed = [(_letters(index), None) for index in range(len(bounds))]
    else:
        placed = None
    if placed is None:
        placed = [(None, None)] * len(bounds)
    return tuple(
        _Part(start, end, column, cell)
        for (start, end), (column, cell) in zip(bounds, placed, strict=True)
    )


def _placed(
    fragment: Fragment, count: int
) -> list[tuple[str | None, Cell | None]] | None:
    """The column and the stored cell of each of the ``count`` parts of a
    spreadsheet's row, from its ``cell_range``, whose columns are its parts', or
    without one, from cells that fill one row, column by column. A cell may be
    left out, as an empty one is. ``None`` when the cells can't be placed: in
    another row, outside the range, twice in one column, or in a range of another
    width than the text."""
    coordinates = [_CELL.fullmatch(cell.cell) for cell in fragment.cells]
    if any(found is None for found in coordinates):
        return None
    rows = {found["row"] for found in coordinates if found is not None}
    if len(rows) != 1:
        return None
    columns = _columns_of(fragment, rows.pop(), coordinates, count)
    if columns is None:
        return None
    stored: dict[str, Cell] = {}
    for cell, found in zip(fragment.cells, coordinates, strict=True):
        column = "" if found is None else found["column"]
        if column not in columns or column in stored:
            return None
        stored[column] = cell
    return [(column, stored.get(column)) for column in columns]


def _columns_of(
    fragment: Fragment,
    row: str,
    coordinates: Sequence[re.Match[str] | None],
    count: int,
) -> list[str] | None:
    if fragment.cell_range is None:
        indexes = sorted(_index(found["column"]) for found in coordinates if found)
        if len(indexes) != count or indexes != list(
            range(indexes[0], indexes[0] + count)
        ):
            return None
        return [_letters(index) for index in indexes]
    ends = fragment.cell_range.split(":")
    # A range of one cell, such as "C12", is that cell at both ends.
    bounds = [_CELL.fullmatch(end) for end in (ends[0], ends[-1])]
    if any(found is None or found["row"] != row for found in bounds):
        return None
    first, last = (_index(found["column"]) for found in bounds if found)
    if last < first or last - first + 1 != count:
        return None
    return [_letters(index) for index in range(first, last + 1)]


def _index(letters: str) -> int:
    """A column's index from 0: A is 0, Z 25, AA 26."""
    index = 0
    for letter in letters:
        index = index * 26 + ord(letter) - ord("A") + 1
    return index - 1


def _letters(index: int) -> str:
    letters = ""
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters


def _fees_in(
    text: str,
    parts: Sequence[_Part],
    amounts: Sequence[AmountReading],
    dates: Sequence[DateReading],
) -> tuple[_Fee, ...]:
    fees: dict[int, _Fee] = {}
    for word in _TYPE_WORDS["fee"].finditer(text):
        index = next(i for i, p in enumerate(parts) if p.start <= word.start() < p.end)
        limit = parts[min(index + 1, len(parts) - 1)].end
        digit = next(
            (
                found.start()
                for found in _DIGIT.finditer(text, word.end(), limit)
                if not any(d.start <= found.start() < d.end for d in dates)
            ),
            None,
        )
        if digit is None:
            continue
        reading = next((r for r in amounts if r.start <= digit < r.end), None)
        end = digit + 1 if reading is None else reading.end
        currency = _CLAUSE_CURRENCY.match(text, end)
        clause_end = end if currency is None else currency.end()
        fees.setdefault(digit, _Fee(word.start(), clause_end, reading))
    return tuple(fees.values())


def _spans(source: _Source, excerpt: str) -> list[_Span]:
    """Each place the fragment's text holds the excerpt whole."""
    text = source.fragment.text
    spans: list[_Span] = []
    start = text.find(excerpt)
    while start != -1:
        span = _Span(source, start, start + len(excerpt))
        if _whole(span, excerpt):
            spans.append(span)
        start = text.find(excerpt, start + 1)
    return spans


def _whole(span: _Span, excerpt: str) -> bool:
    """Whether the span cuts no word at its ends, and no amount, date or number its
    fragment can't read, signs included, lies partly outside it."""
    text = span.source.fragment.text
    if span.start > 0 and text[span.start - 1].isalnum() and excerpt[0].isalnum():
        return False
    if span.end < len(text) and text[span.end].isalnum() and excerpt[-1].isalnum():
        return False
    readings: list[AmountReading | DateReading] = [
        *span.source.amounts,
        *span.source.dates,
    ]
    bounds = [*((r.start, r.end) for r in readings), *span.source.unread]
    return not any(
        start < span.end and span.start < end and not span.holds(start, end)
        for start, end in bounds
    )


def _evidence_missing(checked: _Checked) -> list[ItemIssue]:
    """A material field the item states needs a citation. A type, a currency or
    terms need one whose excerpt a fragment holds: their own checks only warn,
    or check only what the excerpt holds."""
    evidence = checked.evidence
    missing = tuple(
        name
        for name in _MATERIAL_FIELDS
        if getattr(checked.item, name) is not None
        and not (
            evidence.spans_of(name)
            if name in _NEEDING_EXCERPTS
            else evidence.cites_of(name)
        )
    )
    return [api_issue(IssueCode.EVIDENCE_MISSING, missing)] if missing else []


def _amount_in_excerpt(checked: _Checked) -> list[ItemIssue]:
    item = checked.item
    if item.amount is None or not checked.evidence.cites_of("amount"):
        return []
    amount = _storable_amount(item)
    if amount is None:
        return [
            api_issue(
                IssueCode.AMOUNT_NOT_IN_EXCERPT, ("amount",), {"reason": SCALE_EXCEEDED}
            )
        ]
    if _amount_supported(checked.evidence, amount):
        return []
    return [api_issue(IssueCode.AMOUNT_NOT_IN_EXCERPT, ("amount",))]


def _amount_supported(evidence: _Evidence, amount: Decimal) -> bool:
    """Whether the excerpts citing the amount itself show it, in a column that
    may hold it, and in a spreadsheet only in cells that store it. A citation of
    the direction alone never supports it."""
    showing = evidence.showing(amount.copy_abs(), "amount")
    stored = [span.source.shows_as_stored(reading) for span, reading in showing]
    return bool(stored) and all(stored)


def _cell_number(cell: Cell) -> Decimal | None:
    if cell.value_type != "number" or not DECIMAL_STRING.fullmatch(cell.value):
        return None
    return Decimal(cell.value)


def _dates_in_excerpt(checked: _Checked) -> list[ItemIssue]:
    unsupported = tuple(
        name
        for name in _DATE_FIELDS
        if (stated := getattr(checked.item, name)) is not None
        and checked.evidence.cites_of(name)
        and not _date_supported(checked, name, stated)
    )
    if not unsupported:
        return []
    return [api_issue(IssueCode.DATE_NOT_IN_EXCERPT, unsupported)]


def _date_supported(checked: _Checked, name: str, stated: str) -> bool:
    """The date, in a column that may hold it."""
    day = _day(stated)
    if day is None:
        return False
    allowed = _DATE_COLUMNS[name]
    spans = checked.evidence.spans_of(name)
    if checked.draft.spreadsheet:
        return _cell_dates(spans, day, allowed)
    return any(
        r.day == day and span.source.fits(span.source.part_of(r.start), allowed)
        for span in spans
        for r in span.dates()
    )


def _cell_dates(
    spans: Sequence[_Span], day: date, allowed: frozenset[str] | None
) -> bool:
    """A cell that shows or stores the day must do both, and show and store no
    other. A part that shows it but can't be placed in the row, or has no cell,
    supports nothing. A date cell shown as "####", or not at all, shows no day.
    ``allowed`` names the columns that may hold it, or is ``None`` for any."""
    supporting = conflicting = False
    for span in spans:
        carry = span.source.carry
        for part in span.parts():
            if allowed is not None and not span.source.fits(part, allowed):
                continue
            text = span.source.fragment.text[part.start : part.end]
            shown = _shown_days(text, carry)
            stored = None if part.cell is None else _stored_days(part.cell, carry)
            if stored is None or (day not in shown and day not in stored):
                conflicting |= day in shown
                continue
            agree = shown == {day} and stored == {day}
            supporting |= agree
            conflicting |= not agree
    return supporting and not conflicting


def _shown_days(text: str, carry: CarryContext) -> set[date]:
    readings = [*dates_in(text, carry.date_convention), *dates_in(text, _ISO_DATES)]
    return {reading.day for reading in readings}


def _stored_days(cell: Cell, carry: CarryContext) -> set[date]:
    if cell.value_type == "date":
        day = _day(cell.value[:10])
        return set() if day is None else {day}
    return _shown_days(cell.value, carry)


def _day(text: str) -> date | None:
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class _CurrencyReading:
    """The issue the currency's evidence raises, if any, and whether
    reconciliation may count the item in it."""

    issue: ItemIssue | None
    counts: bool


def _currency(checked: _Checked) -> list[ItemIssue]:
    issue = _currency_reading(checked).issue
    return [] if issue is None else [issue]


def _currency_reading(checked: _Checked) -> _CurrencyReading:
    """An amount needs a currency. One its evidence contradicts, or shows only by
    an ambiguous symbol, is ambiguous. One a valid citation doesn't show may come
    from its context, with a warning. What a fee's clause says is the fee's, not
    the amount's. It counts only when nothing contradicts it and its evidence or
    its context shows it."""
    item = checked.item
    if item.amount is None and item.currency is None:
        return _CurrencyReading(None, counts=False)
    ambiguous = _CurrencyReading(
        api_issue(IssueCode.CURRENCY_AMBIGUOUS, ("currency",)), counts=False
    )
    context = checked.context_currency()
    if item.currency not in ISO_4217 or context not in (None, item.currency):
        return ambiguous
    evidence = checked.evidence
    cited = evidence.currency_texts()
    shown = [*cited, *_amount_parts(evidence)]
    named = {code for text in shown for code in currencies_named(text)}
    if named - {item.currency} or any(map(has_ambiguous_currency_symbol, shown)):
        return ambiguous
    stated = any(names_currency(text, item.currency) for text in shown)
    counts = stated or context == item.currency
    if not evidence.spans_of("currency") or any(
        names_currency(text, item.currency) for text in cited
    ):
        return _CurrencyReading(None, counts)
    if context is None:
        return ambiguous
    return _CurrencyReading(
        api_issue(IssueCode.CURRENCY_NOT_IN_EXCERPT, ("currency",)), counts
    )


def _amount_parts(evidence: _Evidence) -> list[str]:
    """The text of each part an excerpt shows the amount in: a currency there is
    the amount's."""
    amount = _storable_amount(evidence.item)
    if amount is None:
        return []
    texts: list[str] = []
    for span, reading in evidence.showing(amount.copy_abs(), "amount"):
        part = span.source.part_of(reading.start)
        texts.append(evidence.text_of(span.source, part.start, part.end))
    return texts


def _terms(checked: _Checked) -> list[ItemIssue]:
    """Stated terms are material too. An excerpt citing the terms must show each
    of their dates, their rate followed by "%", and each expected payment's due
    date and amount, which no "%" follows, all in the cells that store them in a
    spreadsheet; and each payment's currency, which nothing there contradicts."""
    terms = checked.item.terms
    if terms is None or not checked.evidence.cites_of("terms"):
        return []
    spans = checked.evidence.spans_of("terms")
    issues: list[ItemIssue] = []
    payments = [_storable(payment.amount) for payment in terms.expected_payments]
    rate = None if terms.rate is None else _storable(terms.rate)
    if any(
        amount is None or not _term_number(spans, amount.copy_abs(), rate=False)
        for amount in payments
    ) or (
        terms.rate is not None
        and (rate is None or not _term_number(spans, rate, rate=True))
    ):
        issues.append(api_issue(IssueCode.AMOUNT_NOT_IN_EXCERPT, ("terms",)))
    days = [terms.effective_on, terms.maturity_on]
    days += [payment.due_on for payment in terms.expected_payments]
    if not all(
        _term_day(checked, spans, stated) for stated in days if stated is not None
    ):
        issues.append(api_issue(IssueCode.DATE_NOT_IN_EXCERPT, ("terms",)))
    if not _term_currencies(checked, spans):
        issues.append(api_issue(IssueCode.CURRENCY_AMBIGUOUS, ("terms",)))
    return issues


def _term_number(spans: Sequence[_Span], magnitude: Decimal, *, rate: bool) -> bool:
    """A rate is a number "%" follows, and a payment one it doesn't follow."""
    for span in spans:
        source = span.source
        for reading in span.amounts():
            percent = _PERCENT.match(source.fragment.text, reading.end) is not None
            if reading.magnitude != magnitude or percent != rate:
                continue
            if _term_stored(source, reading, rate=rate):
                return True
    return False


def _term_stored(source: _Source, reading: AmountReading, *, rate: bool) -> bool:
    """A rate's cell may store it as a fraction, formatted as a percentage, or as
    the text it shows."""
    if not rate:
        return source.shows_as_stored(reading)
    if not (source.spreadsheet or source.fragment.cells):
        return True
    cell = source.part_of(reading.start).cell
    if cell is None:
        return False
    if cell.value_type == "text":
        written = cell.value
        return "%" in written and reading.magnitude in {
            stored.magnitude
            for stored in amounts_in(
                written,
                source.carry.number_convention,
                source.carry.date_convention,
            )
        }
    stored = _cell_number(cell)
    if stored is None or not STORABLE_DECIMAL_STRING.fullmatch(cell.value):
        return False
    if "%" in (cell.number_format or ""):
        with localcontext(LEDGER_CONTEXT):
            stored *= 100
    return stored.copy_abs() == reading.magnitude


def _term_day(checked: _Checked, spans: Sequence[_Span], stated: str) -> bool:
    day = _day(stated)
    if day is None:
        return False
    if checked.draft.spreadsheet:
        return _cell_dates(spans, day, None)
    return any(r.day == day for span in spans for r in span.dates())


def _term_currencies(checked: _Checked, spans: Sequence[_Span]) -> bool:
    """Each payment's currency is an ISO 4217 one the excerpts name, or else the
    item's context, and they name no other, by a code or an ambiguous symbol."""
    terms = checked.item.terms
    if terms is None:
        return True
    texts = [span.text for span in spans]
    paid = {payment.currency for payment in terms.expected_payments}
    named = {code for text in texts for code in currencies_named(text)}
    if named - paid or any(map(has_ambiguous_currency_symbol, texts)):
        return False
    context = checked.context_currency()
    return all(
        currency in ISO_4217
        and (currency == context or any(names_currency(t, currency) for t in texts))
        for currency in paid
    )


@dataclass(frozen=True, slots=True)
class _Signing:
    """The item's amount signed as its direction and its evidence agree, and
    whether they contradict each other."""

    signed: Decimal | None
    contradicted: bool


def _signing(evidence: _Evidence, amount: Decimal) -> _Signing:
    """A balance keeps the sign it states, and an operation moves its amount by its
    direction, or with none, by the sign its evidence shows. Either counts only
    when its evidence shows exactly that one sign: none shown never agrees, and
    two, or an unclear one, contradict."""
    item = evidence.item
    negative = amount.is_signed()
    magnitude = amount.copy_abs()
    shown = _directions_shown(evidence, magnitude)
    if item.kind == "balance_snapshot":
        stated = "out" if negative else "in"
        contradicted = bool(shown) and shown != {stated}
        return _Signing(amount if shown == {stated} else None, contradicted)
    if item.direction is None:
        contradicted = len(shown) > 1 or "unclear" in shown
        contradicted |= shown == {"in"} and negative
        resolved = None if contradicted or not shown else next(iter(shown))
        return _Signing(_moved(magnitude, resolved), contradicted)
    contradicted = (negative and item.direction == "in") or (
        bool(shown) and shown != {item.direction}
    )
    agreed = not contradicted and shown == {item.direction}
    return _Signing(_moved(magnitude, item.direction if agreed else None), contradicted)


def _moved(magnitude: Decimal, direction: str | None) -> Decimal | None:
    if direction is None:
        return None
    return magnitude if direction == "in" else magnitude.copy_negate()


def _directions_shown(evidence: _Evidence, magnitude: Decimal) -> set[str]:
    """What the excerpts citing the amount or the direction show of it: ``in``,
    ``out``, or ``unclear`` for a sign they can't settle, or that the cell
    storing it doesn't. With debit and credit columns, the column's one meaning
    in its chunk, however little of the row the excerpt quotes."""
    shown: set[str] = set()
    for span, reading in evidence.showing(magnitude, "amount", "direction"):
        shown.add(_direction(evidence.item, span.source, reading))
    return shown


def _direction(item: DraftItem, source: _Source, reading: AmountReading) -> str:
    """A column the chunk declares only a debit or only a credit one gives the
    direction, whatever the document's negative style: a minus in a credit
    column contradicts it. Otherwise the amount's sign does, except that with
    debit and credit columns only a balance's own column signs it."""
    if reading.negative is None or not source.shows_as_stored(reading):
        return "unclear"
    meanings = source.meanings(source.part_of(reading.start)) or frozenset()
    meaning = next(iter(meanings)) if len(meanings) == 1 else ""
    if meaning in _COLUMN_DIRECTIONS:
        column = _COLUMN_DIRECTIONS[meaning]
        return "unclear" if reading.negative and column == "in" else column
    if source.carry.number_convention.negative_style != "debit_credit_columns":
        return "out" if reading.negative else "in"
    if item.kind == "balance_snapshot" and meaning == "balance":
        return "out" if reading.negative else "in"
    return "unclear"


def _sign(checked: _Checked) -> list[ItemIssue]:
    """An operation's direction, or a balance's sign, against its evidence."""
    item = checked.item
    if item.kind not in ("operation", "balance_snapshot"):
        return []
    amount = _storable_amount(item)
    if amount is None or not _signing(checked.evidence, amount).contradicted:
        return []
    field = "direction" if item.kind == "operation" else "amount"
    return [api_issue(IssueCode.SIGN_MISMATCH, (field,))]


def _classification(checked: _Checked) -> list[ItemIssue]:
    item_type = checked.item.type
    texts = [span.text for span in checked.evidence.spans_of("type")]
    if item_type is None or not texts:
        return []
    own = _TYPE_WORDS.get(item_type)
    if own is not None:
        verified = any(own.search(text) for text in texts)
    else:
        verified = not any(
            words.search(text) for words in _TYPE_WORDS.values() for text in texts
        )
    if verified:
        return []
    return [api_issue(IssueCode.CLASSIFICATION_UNVERIFIED, ("type",))]


type _FeeAmount = tuple[Decimal | None, str | None]


def _fees(checked: _Checked) -> list[ItemIssue]:
    """The fee components, by amount and currency, each as often as it occurs, must
    be the fees the evidence states. A fee item is its own fee."""
    item = checked.item
    if item.kind != "operation":
        return []
    stated = Counter(_fees_stated(checked.evidence).values())
    amount = _storable_amount(item)
    if item.type == "fee" and amount is not None:
        stated -= Counter({(amount.copy_abs(), item.currency): 1})
    components: Counter[_FeeAmount] = Counter(
        (Decimal(component.amount).copy_abs(), component.currency)
        for component in item.components
        if component.component == "fee"
    )
    if stated == components:
        return []
    return [api_issue(IssueCode.FEE_MISMATCH, ("components",))]


def _fees_stated(evidence: _Evidence) -> dict[tuple[str, int], _FeeAmount]:
    """Each fee any of the item's excerpts states, with its currency. Keyed by
    where it stands, so two excerpts quoting one fee state it once."""
    stated: dict[tuple[str, int], _FeeAmount] = {}
    for cite in evidence.cites:
        for span in cite.spans:
            source = span.source
            for fee in source.fees:
                if span.holds(fee.word_start, fee.clause_end):
                    key = (source.fragment.ref, fee.word_start)
                    magnitude = None if fee.reading is None else fee.reading.magnitude
                    stated[key] = (magnitude, _fee_currency(evidence.item, source, fee))
    return stated


def _fee_currency(item: DraftItem, source: _Source, fee: _Fee) -> str | None:
    """The currency the fee's clause names, or else the item's. A fee its cell
    doesn't store, or in an ambiguous symbol or two currencies, has a currency no
    component has."""
    clause = source.fragment.text[fee.word_start : fee.clause_end]
    named = currencies_named(clause)
    if (
        fee.reading is None
        or not source.shows_as_stored(fee.reading)
        or has_ambiguous_currency_symbol(clause)
        or len(named) > 1
    ):
        return _UNCLEAR_CURRENCY
    currency = named.pop() if named else item.currency
    return currency if currency in ISO_4217 else _UNCLEAR_CURRENCY


def _account_mapped(checked: _Checked) -> list[ItemIssue]:
    if checked.item.account_ref in checked.draft.mapped_refs:
        return []
    return [api_issue(IssueCode.ACCOUNT_UNMAPPED, ("account_ref",))]


# In the order their issues are listed on an item.
_CHECKS: Final[tuple[Callable[[_Checked], list[ItemIssue]], ...]] = (
    _evidence_missing,
    _amount_in_excerpt,
    _dates_in_excerpt,
    _currency,
    _terms,
    _sign,
    _classification,
    _fees,
    _account_mapped,
)

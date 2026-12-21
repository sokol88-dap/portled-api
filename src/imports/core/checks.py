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
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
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
    ExpectedPayment,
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
_CURRENCY_ONLY: Final = frozenset({"currency"})
# A percent sign written after a rate, and a digit that starts a number.
_PERCENT: Final = re.compile(r"\s*%")
# A currency's code, or a symbol, written beside a payment's amount.
# The code, the Nordic "kr", which conventions.py reads as ambiguous, or a
# symbol.
_MARK_WORD: Final = r"(?:[A-Z]{3}|(?i:kr))(?![A-Za-z])"
_CURRENCY_MARK: Final = re.compile(rf"{_MARK_WORD}|[^\w\s]")
_CODE_WORD: Final = re.compile(rf"(?<![A-Za-z]){_MARK_WORD}")
_MARK_AFTER: Final = re.compile(rf"[^\S\n]*({_MARK_WORD}|[^\w\s])")
_MARK_BEFORE: Final = re.compile(
    r"(?<![A-Za-z])((?:[A-Z]{3}|(?i:kr))|[^\w\s])[^\S\n]*\Z"
)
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
# A component's role: the gross by its own word or its income's, a withholding
# by a tax's.
_GROSS_WORDS: Final = _words(("gross",), ("брутто",))
# A net labelled so is never a gross or a deduction.
_NET_WORDS: Final = _words(("net",), ("нетто",))
_WITHHOLDING_WORDS: Final = _TYPE_WORDS["tax_withheld"]
_INCOME_TYPES: Final = frozenset({"interest", "dividend"})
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
_CLAUSE_CURRENCY: Final = re.compile(rf"\s*(?:{_MARK_WORD}|[^\w\s|.,])")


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
    context support it. ``None`` for either it can't. ``components_shown`` says
    whether the item has components, and the excerpts citing them show each
    one; ``fees_agree`` whether the fees its evidence states are its fee
    components, components or not; and ``balance_on`` is a balance's date, if its
    evidence shows it."""

    signed: Decimal | None
    currency: str | None
    components_shown: bool = False
    fees_agree: bool = True
    balance_on: str | None = None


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
class _Clause:
    """What a fragment states of a fee, a gross or a withholding: the first
    number after a word for it, in its part or the next, that is no date. The
    clause runs from the word to the number and a currency written right after
    it, and an excerpt states it once it holds the word and the number.
    ``reading`` is ``None`` when the convention can't read the number, or "%"
    follows it: it then matches no component."""

    word_start: int
    amount_end: int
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
    fees: tuple[_Clause, ...]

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

    def may_hold(self, part: _Part, allowed: frozenset[str]) -> bool:
        """Whether the part's column may hold one of ``allowed``, among other
        meanings or not: one the chunk declares nothing of, or declares one of
        them."""
        meanings = self.meanings(part)
        return not meanings or bool(meanings & allowed)

    def may_hold_currency(self, part: _Part) -> bool:
        """Whether a currency may stand in the part: in a column the chunk
        declares a currency one, among other meanings or not, or declares
        nothing of."""
        return self.may_hold(part, _CURRENCY_ONLY)

    def is_fee(self, reading: AmountReading) -> bool:
        return any(fee.reading == reading for fee in self.fees)

    def in_fee_clause(self, part: _Part) -> bool:
        return any(
            fee.word_start < part.end and part.start < fee.clause_end
            for fee in self.fees
        )

    def is_rate(self, reading: AmountReading) -> bool:
        """A number "%" follows is a rate, never money."""
        return _PERCENT.match(self.fragment.text, reading.end) is not None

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
        fee item, and a rate is never money."""
        allowed = _AMOUNT_COLUMNS.get(self.item.kind, _ANY_AMOUNT_COLUMN)
        return [
            (span, reading)
            for span, reading in self._readings_of(magnitude, fields)
            if span.source.fits(span.source.part_of(reading.start), allowed)
        ]

    def signing(
        self, magnitude: Decimal, *fields: str
    ) -> list[tuple[_Span, AmountReading]]:
        """Each reading of the amount that may sign it: as ``showing``, and also in
        a column the chunk declares one that may hold the amount among other
        meanings, such as ``debit`` and ``description``, whose sign is unclear."""
        allowed = _AMOUNT_COLUMNS.get(self.item.kind, _ANY_AMOUNT_COLUMN)
        return [
            (span, reading)
            for span, reading in self._readings_of(magnitude, fields)
            if span.source.may_hold(span.source.part_of(reading.start), allowed)
        ]

    def _readings_of(
        self, magnitude: Decimal, fields: Sequence[str]
    ) -> list[tuple[_Span, AmountReading]]:
        """A rate, a withholding's number, and for any item but a fee, a fee's,
        are never the item's amount."""
        found: list[tuple[_Span, AmountReading]] = []
        for span in self.spans_of(*fields):
            withheld = _withheld(self.item, span.source)
            found += [
                (span, reading)
                for reading in span.amounts()
                if reading.magnitude == magnitude
                and not span.source.is_rate(reading)
                and reading.start not in withheld
                and (self.item.type == "fee" or not span.source.is_fee(reading))
            ]
        return found

    def amount_parts(self) -> set[tuple[str, int]]:
        """Where the parts showing the amount, as their cells store it, start."""
        amount = _storable_amount(self.item)
        if amount is None:
            return set()
        return {
            (span.source.fragment.ref, span.source.part_of(reading.start).start)
            for span, reading in self.showing(amount.copy_abs(), "amount")
            if span.source.shows_as_stored(reading)
        }

    def said(
        self,
        source: _Source,
        part: _Part,
        shown: str,
        amount_parts: Collection[tuple[str, int]],
    ) -> _Said:
        """What the part says of the item's currency. For any item but a fee, a
        cell of a fee's clause stores the fee's currency, not the item's: what
        else it shows of a currency, it must store with the fee's."""
        amount_cell = (source.fragment.ref, part.start) in amount_parts
        if self.item.type != "fee" and source.in_fee_clause(part):
            if not _names_a_currency(shown):
                return _Said((shown,), stored_as_shown=True)
            # It shows the item's currency too: it must store it as the item's.
            stored = _stores_currency_shown(source, part, amount_cell=amount_cell)
            return _Said((shown,), stored)
        return _said(source, part, shown, amount_cell=amount_cell)

    def text_of(self, source: _Source, start: int, end: int) -> str:
        """What the evidence says of the item itself: for any item but a fee, the
        text without its fees."""
        if self.item.type == "fee":
            return source.fragment.text[start:end]
        return source.without_fees(start, end)

    def currency_said(self) -> list[_Said]:
        """What each part of the excerpts citing the currency that may hold the
        item's currency says of it, without its fees."""
        amount_parts = self.amount_parts()
        said: list[_Said] = []
        for span in self.spans_of("currency"):
            source = span.source
            for part in source.parts:
                start, end = max(part.start, span.start), min(part.end, span.end)
                if start < end and (
                    source.fits(part, _CURRENCY_COLUMNS)
                    or source.may_hold_currency(part)
                ):
                    text = self.text_of(source, start, end)
                    said.append(self.said(source, part, text, amount_parts))
        return said

    def amount_rows_said(self) -> list[_Said]:
        """What each row showing the amount says of its currency: the part the
        amount stands in, and each part of the row that may hold its currency,
        however much of the row the excerpt quotes, without its fees."""
        amount = _storable_amount(self.item)
        if amount is None:
            return []
        amount_parts = self.amount_parts()
        said: list[_Said] = []
        for span, reading in self.showing(amount.copy_abs(), "amount"):
            source = span.source
            own = source.part_of(reading.start)
            for part in source.parts:
                if part == own or source.may_hold_currency(part):
                    text = self.text_of(source, part.start, part.end)
                    said.append(self.said(source, part, text, amount_parts))
        return said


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
    it, and either shows it; whether its fees and components are shown, and a
    balance's date, as their checks read them."""
    checked = _Checked(_evidence(item, cited, spreadsheet=draft.spreadsheet), draft)
    evidence = checked.evidence
    amount = _storable_amount(item)
    signed = None
    if (
        item.kind in ("operation", "balance_snapshot")
        and amount is not None
        and _amount_supported(evidence, amount)
    ):
        signed = _signing(evidence, amount).signed
    currency = item.currency if _currency_reading(checked).counts else None
    fees_agree = item.kind != "operation" or _fees_agree(evidence)
    shown = bool(item.components) and fees_agree and _deductions_shown(evidence)
    return Counted(signed, currency, shown, fees_agree, _balance_on(checked))


def _balance_on(checked: _Checked) -> str | None:
    """A balance's date, only if the excerpts citing it show it: no other date
    tells two balances of a ledger apart as successive."""
    item = checked.item
    day = item.booked_on
    if item.kind != "balance_snapshot" or day is None:
        return None
    if checked.evidence.cites_of("booked_on") and _date_supported(
        checked, "booked_on", day
    ):
        return day
    return None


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
        _clauses_in(fragment.text, parts, amounts, read_dates, _TYPE_WORDS["fee"]),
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


def _clauses_in(
    text: str,
    parts: Sequence[_Part],
    amounts: Sequence[AmountReading],
    dates: Sequence[DateReading],
    words: re.Pattern[str],
) -> tuple[_Clause, ...]:
    fees: dict[int, _Clause] = {}
    for word in words.finditer(text):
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
        if _PERCENT.match(text, end):
            reading = None
        currency = _CLAUSE_CURRENCY.match(text, end)
        clause_end = end if currency is None else currency.end()
        fees.setdefault(digit, _Clause(word.start(), end, clause_end, reading))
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
            agree = _agreed_day(part, text, carry) == day
            supporting |= agree
            conflicting |= not agree
    return supporting and not conflicting


def _agreed_day(part: _Part, text: str, carry: CarryContext) -> date | None:
    """The one day a spreadsheet's cell shows, as ``text``, and stores alike."""
    if part.cell is None:
        return None
    shown = _shown_days(text, carry)
    if len(shown) != 1 or shown != _stored_days(part.cell, carry):
        return None
    return next(iter(shown))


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
    """An amount needs a currency. One its evidence contradicts, the amount's own
    row included, or shows only by an ambiguous symbol, or by a currency cell
    that doesn't store it, is ambiguous. One a valid citation doesn't show may
    come from its context, with a warning. What a fee's clause says is the
    fee's, not the amount's. It counts only when nothing contradicts it and its
    evidence or its context shows it."""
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
    cited_said = evidence.currency_said()
    said = [*cited_said, *evidence.amount_rows_said()]
    if not all(part.stored_as_shown for part in said):
        return ambiguous
    cited = [text for part in cited_said for text in part.texts]
    shown = [text for part in said for text in part.texts]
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


@dataclass(frozen=True, slots=True)
class _Said:
    """What a part of the evidence says of a currency: its text, and what a
    spreadsheet's cell there stores. ``stored_as_shown`` is false for a currency
    cell that stores another currency than it shows, or none."""

    texts: tuple[str, ...]
    stored_as_shown: bool


def _said(source: _Source, part: _Part, shown: str, *, amount_cell: bool) -> _Said:
    """A cell the row leaves out says nothing: the text alone is read."""
    cell = part.cell
    if cell is None:
        return _Said((shown,), stored_as_shown=True)
    stored_as_shown = _stores_currency_shown(source, part, amount_cell=amount_cell)
    return _Said((shown, cell.value), stored_as_shown)


def _stores_currency_shown(source: _Source, part: _Part, *, amount_cell: bool) -> bool:
    """A cell that shows a currency must store it, whatever its type, and in the
    same role: what its fees' clauses say, and what the rest says. An empty
    value, a number, a date, a code of no currency, such as "ATM", another
    currency, or the item's and a fee's swapped, supports none. Only the
    ``amount_cell``, the number cell that stores the supported amount it shows
    with its currency, stores the number."""
    cell = part.cell
    shown = source.fragment.text[part.start : part.end]
    if cell is None or not _names_a_currency(shown):
        return True
    if cell.value_type == "number" and amount_cell:
        return True
    carry = source.carry
    for shown_role, stored_role in zip(
        _by_role(shown, carry), _by_role(cell.value, carry), strict=True
    ):
        stored = currencies_named(stored_role)
        if stored != currencies_named(shown_role) or (
            _names_a_currency(shown_role) and not stored
        ):
            return False
    return True


def _by_role(text: str, carry: CarryContext) -> tuple[str, str]:
    """What ``text`` says outside its fees' clauses, and what within them."""
    numbers, dates = carry.number_convention, carry.date_convention
    whole = (_Part(0, len(text), None, None),)
    clauses = _clauses_in(
        text,
        whole,
        amounts_in(text, numbers, dates),
        dates_in(text, dates),
        _TYPE_WORDS["fee"],
    )
    outside, within = list(text), [" "] * len(text)
    for clause in clauses:
        for position in range(clause.word_start, clause.clause_end):
            within[position], outside[position] = text[position], " "
    return "".join(outside), "".join(within)


def _terms(checked: _Checked) -> list[ItemIssue]:
    """Stated terms are material too. An excerpt citing the terms must show each
    of their dates, their rate followed by "%", and each expected payment, its
    signed amount bound to its due date in its own evidence, all in the cells
    that store them in a spreadsheet; and each payment's currency, which nothing
    there contradicts."""
    terms = checked.item.terms
    if terms is None or not checked.evidence.cites_of("terms"):
        return []
    spans = checked.evidence.spans_of("terms")
    shown = _payments_shown(spans)
    issues: list[ItemIssue] = []
    rate = None if terms.rate is None else _storable(terms.rate)
    if not _payment_amounts(terms.expected_payments, shown) or (
        terms.rate is not None and (rate is None or not _rate_shown(spans, rate))
    ):
        issues.append(api_issue(IssueCode.AMOUNT_NOT_IN_EXCERPT, ("terms",)))
    days = [terms.effective_on, terms.maturity_on]
    days += [payment.due_on for payment in terms.expected_payments]
    if not all(
        _term_day(checked, spans, stated) for stated in days if stated is not None
    ):
        issues.append(api_issue(IssueCode.DATE_NOT_IN_EXCERPT, ("terms",)))
    if not _term_currencies(checked, spans, shown):
        issues.append(api_issue(IssueCode.CURRENCY_AMBIGUOUS, ("terms",)))
    return issues


def _rate_shown(spans: Sequence[_Span], rate: Decimal) -> bool:
    """A rate is a number "%" follows, with the sign it shows."""
    return any(
        span.source.is_rate(reading)
        and reading.signed == rate
        and _rate_stored(span.source, reading)
        for span in spans
        for reading in span.amounts()
    )


@dataclass(frozen=True, slots=True)
class _PaymentShown:
    """A payment a fragment shows: its amount, signed as shown, bound by the
    fragment's layout to one due date, and the currency its row writes beside
    the amount. ``currency`` is ``None`` when none is, and ``_UNCLEAR_CURRENCY``
    when what is can't name one. ``amount_at`` and ``due_at`` are where they
    stand, which an excerpt must hold for it to show the payment, and
    ``amount_part`` where the amount's part starts."""

    due: date
    amount: Decimal | None
    currency: str | None
    amount_at: tuple[int, int]
    due_at: tuple[int, int]
    amount_part: int


@dataclass(frozen=True, slots=True)
class _Day:
    """A date a part shows, where it stands, and whether its cell, in a
    spreadsheet, stores it as shown."""

    start: int
    end: int
    day: date
    stored: bool


@dataclass(frozen=True, slots=True)
class _Segment:
    """One part of a fragment's row as it shows: its dates, the numbers that can
    be a payment's amount, whether it has words beside them, and whether it
    shows only a currency. What its cells store is checked once a payment is
    bound, so a cell storing otherwise still stands where it shows."""

    part: _Part
    days: tuple[_Day, ...]
    amounts: tuple[AmountReading, ...]
    worded: bool
    currency_only: bool


def _payments_shown(spans: Sequence[_Span]) -> list[tuple[str, _PaymentShown]]:
    """Each payment the excerpts show, by its fragment, once however many quote
    it. A payment is bound in its whole fragment, so no excerpt that clips it
    binds it otherwise; an excerpt shows it only by holding its amount and its
    due date."""
    shown: dict[tuple[str, int], tuple[str, _PaymentShown]] = {}
    for span in spans:
        ref = span.source.fragment.ref
        for payment in _payments_in(span.source):
            if span.holds(*payment.amount_at) and span.holds(*payment.due_at):
                shown[(ref, payment.amount_at[0])] = (ref, payment)
    return list(shown.values())


def _payments_in(source: _Source) -> list[_PaymentShown]:
    """An amount is bound to a due date in its own part, or else, standing in a
    part of its own with at most its currency, to the date of a part that shows
    that date alone. Either way, if the first amount of a run follows a date,
    each amount takes the nearest date before it, and otherwise the nearest
    after it, with no other amount between: an amount left without one, or a
    part showing two dates, or words beside them, binds none. The layout is the
    one the row shows; a binding whose cells don't store what they show is no
    payment."""
    segments = _segments(source)
    bound: list[tuple[int, AmountReading, _Day]] = []
    kinds: list[str] = []
    for index, segment in enumerate(segments):
        if segment.days and segment.amounts:
            tokens = sorted(
                [
                    *((day.start, "date", n) for n, day in enumerate(segment.days)),
                    *((r.start, "amount", n) for n, r in enumerate(segment.amounts)),
                ]
            )
            for amount_at, date_at in _pairs([kind for _, kind, _ in tokens]):
                reading = segment.amounts[tokens[amount_at][2]]
                bound.append((index, reading, segment.days[tokens[date_at][2]]))
            kinds.append("barrier")
        else:
            kinds.append(_standing(segment))
    for amount_index, date_index in _pairs(kinds):
        (reading,) = segments[amount_index].amounts
        (day,) = segments[date_index].days
        bound.append((amount_index, reading, day))
    return [
        _payment(source, segments, index, reading, day)
        for index, reading, day in bound
        if day.stored and source.shows_as_stored(reading)
    ]


def _standing(segment: _Segment) -> str:
    """What a part without both a date and an amount offers a binding across
    parts: a ``date`` or an ``amount`` standing alone, ``none``, or a
    ``barrier`` that no binding crosses."""
    if not segment.worded and len(segment.days) == 1 and not segment.amounts:
        return "date"
    if not segment.worded and len(segment.amounts) == 1 and not segment.days:
        return "amount"
    if segment.days or segment.amounts:
        return "barrier"
    return "none"


def _pairs(kinds: Sequence[str]) -> list[tuple[int, int]]:
    """Each ``amount`` paired with a ``date`` of its run, between ``barrier``s."""
    pairs: list[tuple[int, int]] = []
    start = 0
    for end in [*(i for i, kind in enumerate(kinds) if kind == "barrier"), len(kinds)]:
        amounts = [i for i in range(start, end) if kinds[i] == "amount"]
        if amounts:
            step = -1 if "date" in kinds[start : amounts[0]] else 1
            for at in amounts:
                index = at + step
                while start <= index < end and kinds[index] != "amount":
                    if kinds[index] == "date":
                        pairs.append((at, index))
                        break
                    index += step
        start = end + 1
    return pairs


def _segments(source: _Source) -> list[_Segment]:
    """The fragment's parts, read whole: a number among words is a label, such
    as "Term deposit 41", unless its currency is written beside it."""
    segments: list[_Segment] = []
    for part in source.parts:
        worded = _worded(source, part)
        amounts = tuple(
            r
            for r in source.amounts
            if part.start <= r.start
            and r.end <= part.end
            and not source.is_rate(r)
            and (not worded or _currency_marks(source, part, r))
        )
        text = source.fragment.text[part.start : part.end]
        segments.append(
            _Segment(
                part,
                _segment_days(source, part),
                amounts,
                worded,
                _CURRENCY_MARK.fullmatch(text.strip()) is not None
                and _names_a_currency(text),
            )
        )
    return segments


def _worded(source: _Source, part: _Part) -> bool:
    """Whether the part holds words beside its numbers, dates and currencies."""
    start = part.start
    text = list(source.fragment.text[start : part.end])
    readings: list[AmountReading | DateReading] = [*source.amounts, *source.dates]
    for reading in readings:
        for position in range(max(reading.start, start), min(reading.end, part.end)):
            text[position - start] = " "
    # Only a currency's code or "kr" is no word: "REF" or "Ref" is one.
    rest = _CODE_WORD.sub(
        lambda found: " " if _names_a_currency(found[0]) else found[0], "".join(text)
    )
    return any(character.isalpha() for character in rest)


def _currency_marks(source: _Source, part: _Part, reading: AmountReading) -> list[str]:
    """Each currency's code or symbol written right after the amount, right
    before it, and within its reading, as in "-₾45.50"."""
    text = source.fragment.text
    after = _MARK_AFTER.match(text, reading.end, part.end)
    before = _MARK_BEFORE.search(text, part.start, reading.start)
    marks = [
        *([] if after is None else [after[1]]),
        *([] if before is None else [before[1]]),
        *text[reading.start : reading.end],
    ]
    return [mark for mark in marks if _names_a_currency(mark)]


def _names_a_currency(text: str) -> bool:
    return bool(currencies_named(text)) or has_ambiguous_currency_symbol(text)


def _segment_days(source: _Source, part: _Part) -> tuple[_Day, ...]:
    """The dates the part shows, each once, with where they stand. In a
    spreadsheet, as the document's convention or as ISO dates, each stored only
    if its cell shows and stores that one day alike."""
    start, end = part.start, part.end
    if not source.spreadsheet:
        return tuple(
            _Day(r.start, r.end, r.day, stored=True)
            for r in source.dates
            if start <= r.start < end
        )
    text = source.fragment.text[start:end]
    carry = source.carry
    agreed = _agreed_day(part, text, carry)
    readings = [*dates_in(text, carry.date_convention), *dates_in(text, _ISO_DATES)]
    shown = sorted({(start + r.start, start + r.end, r.day) for r in readings})
    return tuple(_Day(at, until, day, day == agreed) for at, until, day in shown)


def _payment(
    source: _Source,
    segments: Sequence[_Segment],
    index: int,
    reading: AmountReading,
    day: _Day,
) -> _PaymentShown:
    """The payment, in the currency its row writes beside its amount, on both
    sides and in the neighbouring parts that show only a currency. Two
    currencies, an ambiguous symbol, or a cell there that doesn't store the
    currency it shows, leave it unclear."""
    segment = segments[index]
    text = source.fragment.text
    marks = _currency_marks(source, segment.part, reading)
    said = [
        _said(
            source,
            neighbour.part,
            text[neighbour.part.start : neighbour.part.end],
            amount_cell=False,
        )
        for neighbour in segments[max(index - 1, 0) : index + 2]
        if neighbour.currency_only
    ]
    said.append(
        _said(
            source,
            segment.part,
            text[segment.part.start : segment.part.end],
            amount_cell=True,
        )
    )
    shown = [*marks, *(t for part in said[:-1] for t in part.texts[:1])]
    named = {code for mark in shown for code in currencies_named(mark)}
    if not all(part.stored_as_shown for part in said) or (
        shown and (len(named) != 1 or any(map(has_ambiguous_currency_symbol, shown)))
    ):
        currency: str | None = _UNCLEAR_CURRENCY
    else:
        currency = named.pop() if named else None
    return _PaymentShown(
        day.day,
        reading.signed,
        currency,
        (reading.start, reading.end),
        (day.start, day.end),
        segment.part.start,
    )


def _payment_amounts(
    payments: Sequence[ExpectedPayment], shown: Sequence[tuple[str, _PaymentShown]]
) -> bool:
    """Each payment is one the excerpts show, by its due date and its signed
    amount, and none is shown once for two payments."""
    needed: Counter[tuple[date, Decimal]] = Counter()
    for payment in payments:
        amount, due = _storable(payment.amount), _day(payment.due_on)
        if amount is None or due is None:
            return False
        needed[(due, amount)] += 1
    available = Counter((p.due, p.amount) for _, p in shown if p.amount is not None)
    return needed <= available


def _rate_stored(source: _Source, reading: AmountReading) -> bool:
    """A rate's cell may store it as a fraction, formatted as a percentage, or as
    the text it shows."""
    if not (source.spreadsheet or source.fragment.cells):
        return True
    cell = source.part_of(reading.start).cell
    if cell is None:
        return False
    if cell.value_type == "text":
        written = cell.value
        return any(
            stored.signed == reading.signed
            and _PERCENT.match(written, stored.end) is not None
            for stored in amounts_in(
                written,
                source.carry.number_convention,
                source.carry.date_convention,
            )
        )
    stored = _cell_number(cell)
    if stored is None or not STORABLE_DECIMAL_STRING.fullmatch(cell.value):
        return False
    if "%" in (cell.number_format or ""):
        with localcontext(LEDGER_CONTEXT):
            stored *= 100
    return stored == reading.signed


def _term_day(checked: _Checked, spans: Sequence[_Span], stated: str) -> bool:
    day = _day(stated)
    if day is None:
        return False
    if checked.draft.spreadsheet:
        return _cell_dates(spans, day, None)
    return any(r.day == day for span in spans for r in span.dates())


def _term_currencies(
    checked: _Checked,
    spans: Sequence[_Span],
    shown: Sequence[tuple[str, _PaymentShown]],
) -> bool:
    """Each payment's currency is an ISO 4217 one, matched to a payment the
    excerpts show, each shown once: the currency its row writes beside it, or
    with none written there, the item's context. No payment borrows another's
    currency. The excerpts name no currency of no payment, show no ambiguous
    symbol, and every cell they show stores the currency it shows."""
    terms = checked.item.terms
    if terms is None:
        return True
    amount_parts = {(ref, payment.amount_part) for ref, payment in shown}
    said = [
        _said(
            span.source,
            part,
            span.source.fragment.text[part.start : part.end],
            amount_cell=(span.source.fragment.ref, part.start) in amount_parts,
        )
        for span in spans
        for part in span.parts()
    ]
    if not all(part.stored_as_shown for part in said):
        return False
    # The excerpts, and what the cells they show store.
    texts = [span.text for span in spans]
    texts += [text for part in said for text in part.texts[1:]]
    paid = {payment.currency for payment in terms.expected_payments}
    named = {code for text in texts for code in currencies_named(text)}
    if named - paid or any(map(has_ambiguous_currency_symbol, texts)):
        return False
    context = checked.context_currency()
    return _payment_currencies(
        terms.expected_payments, shown, lambda currency: currency == context
    )


def _payment_currencies(
    payments: Sequence[ExpectedPayment],
    shown: Sequence[tuple[str, _PaymentShown]],
    in_context: Callable[[str], bool],
) -> bool:
    """Each payment takes a shown payment of its due date and amount once: one
    in its currency first, else one with no currency beside it, if its currency
    is the context's. A payment none is left for needs its currency to be the
    context's."""
    beside: dict[tuple[date, Decimal], list[str | None]] = {}
    for _, p in shown:
        if p.amount is not None:
            beside.setdefault((p.due, p.amount), []).append(p.currency)
    waiting: list[tuple[list[str | None] | None, str]] = []
    for payment in payments:
        if payment.currency not in ISO_4217:
            return False
        amount, due = _storable(payment.amount), _day(payment.due_on)
        found = None if amount is None or due is None else beside.get((due, amount))
        if found is not None and payment.currency in found:
            found.remove(payment.currency)
        else:
            waiting.append((found, payment.currency))
    for found, currency in waiting:
        if not in_context(currency):
            return False
        # Shown payments used up leave the amount unsupported, which its check
        # reports; one left in another currency contradicts this one.
        if found:
            if None not in found:
                return False
            found.remove(None)
    return True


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
    for span, reading in evidence.signing(magnitude, "amount", "direction"):
        shown.add(_direction(evidence.item, span.source, reading))
    return shown


def _direction(item: DraftItem, source: _Source, reading: AmountReading) -> str:
    """A column the chunk declares only a debit or only a credit one gives the
    direction, whatever the document's negative style: a minus in a credit
    column contradicts it. A column it declares more than one meaning gives
    none. Otherwise the amount's sign does, except that with debit and credit
    columns only a balance's own column signs it."""
    if reading.negative is None or not source.shows_as_stored(reading):
        return "unclear"
    meanings = source.meanings(source.part_of(reading.start)) or frozenset()
    if len(meanings) > 1:
        return "unclear"
    meaning = next(iter(meanings), "")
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
    if checked.item.kind != "operation" or _fees_agree(checked.evidence):
        return []
    return [api_issue(IssueCode.FEE_MISMATCH, ("components",))]


def _fees_agree(evidence: _Evidence) -> bool:
    """The fee components, by amount and currency, each as often as it occurs, must
    be the fees the evidence states, and the excerpts citing the components must
    state them. A fee item is its own fee."""
    item = evidence.item
    own: Counter[_FeeAmount] = Counter()
    amount = _storable_amount(item)
    if item.type == "fee" and amount is not None:
        own[(amount.copy_abs(), item.currency)] = 1
    every = [span for cite in evidence.cites for span in cite.spans]
    stated = Counter(_fees_stated(item, every).values()) - own
    components: Counter[_FeeAmount] = Counter(
        (Decimal(component.amount).copy_abs(), component.currency)
        for component in item.components
        if component.component == "fee"
    )
    citing = _fees_stated(item, evidence.spans_of("components"))
    shown = Counter(citing.values()) - own
    return stated == components and (not components or shown == components)


def _fees_stated(
    item: DraftItem, spans: Sequence[_Span]
) -> dict[tuple[str, int], _FeeAmount]:
    """Each fee the excerpts state, with its currency. Keyed by where it stands,
    so two excerpts quoting one fee state it once. A fee whose number another of
    the item's roles claims too, or whose sign is unclear, has no amount a
    component has."""
    stated: dict[tuple[str, int], _FeeAmount] = {}
    for span in spans:
        source = span.source
        claims = _claims(_clauses_by_role(item, source))
        for fee in source.fees:
            if not span.holds(fee.word_start, fee.amount_end):
                continue
            reading = fee.reading
            clear = (
                reading is not None
                and reading.negative is not None
                and claims[reading.start] == {"fee"}
            )
            magnitude = reading.magnitude if clear and reading else None
            key = (source.fragment.ref, fee.word_start)
            stated[key] = (magnitude, _clause_currency(source, fee, item))
    return stated


def _clause_currency(source: _Source, clause: _Clause, item: DraftItem) -> str | None:
    """The currency a clause names, or else the item's. A clause whose number its
    cell doesn't store, in an ambiguous symbol or two currencies, or a cell of
    which doesn't store the currency it shows, has a currency no component
    has."""
    written = source.fragment.text[clause.word_start : clause.clause_end]
    named = currencies_named(written)
    if (
        clause.reading is None
        or not source.shows_as_stored(clause.reading)
        or has_ambiguous_currency_symbol(written)
        or len(named) > 1
        or not all(
            _stores_currency_shown(
                source,
                part,
                amount_cell=part.start <= clause.reading.start < part.end,
            )
            for part in source.parts
            if part.start < clause.clause_end and clause.word_start < part.end
        )
    ):
        return _UNCLEAR_CURRENCY
    currency = named.pop() if named else item.currency
    return currency if currency in ISO_4217 else _UNCLEAR_CURRENCY


def _clauses_by_role(item: DraftItem, source: _Source) -> dict[str, list[_Clause]]:
    """The clauses of each role a number of the fragment may play for the item:
    its fees, and for an item with components, its gross, its net and its
    withholdings, whether it claims them or not. A role a word names, such as
    "gross" or "net", takes precedence over the income's own words, which name
    its gross only in a fragment that names none."""
    found: dict[str, list[_Clause]] = {"fee": list(source.fees)}
    if not item.components:
        return found
    gross = _role_clauses(source, _GROSS_WORDS)
    claimed = {component.component for component in item.components}
    if not gross and "gross" in claimed and item.type in _INCOME_TYPES:
        gross = _role_clauses(source, _TYPE_WORDS[item.type])
    found["gross"] = gross
    found["net"] = _role_clauses(source, _NET_WORDS)
    found["withholding"] = _role_clauses(source, _WITHHOLDING_WORDS)
    return found


def _role_clauses(source: _Source, words: re.Pattern[str]) -> list[_Clause]:
    return list(
        _clauses_in(
            source.fragment.text, source.parts, source.amounts, source.dates, words
        )
    )


def _claims(clauses: Mapping[str, Sequence[_Clause]]) -> defaultdict[int, set[str]]:
    """The roles that claim each number of the fragment, by where it starts,
    however much of it any excerpt quotes."""
    claims: defaultdict[int, set[str]] = defaultdict(set)
    for role, held in clauses.items():
        for clause in held:
            if clause.reading is not None:
                claims[clause.reading.start].add(role)
    return claims


def _components(checked: _Checked) -> list[ItemIssue]:
    """A gross or a withholding the excerpts citing the components don't show is
    unsupported. Fees have their own check."""
    item = checked.item
    if item.kind != "operation" or _deductions_shown(checked.evidence):
        return []
    return [api_issue(IssueCode.AMOUNT_NOT_IN_EXCERPT, ("components",))]


def _deductions_shown(evidence: _Evidence) -> bool:
    """Whether the excerpts citing the components show the gross and each
    withholding, each by a number of its own that a clause of its role states
    and no other role's does: after "gross" or the income's own words for the
    gross, and after a word for a tax for a withholding. The number is no rate,
    its cell stores it in a spreadsheet, a gross is shown positive and a
    withholding with a clear sign, and its clause names its currency, or else
    it is the item's. The withholdings any of the item's excerpts states must
    be its withholding components, as the fees must be its fee components."""
    needed: Counter[_RoleAmount] = Counter()
    for component in evidence.item.components:
        if component.component == "fee":
            continue
        amount = _storable(component.amount)
        if amount is None or (component.component == "gross" and amount.is_signed()):
            return False
        needed[(component.component, amount.copy_abs(), component.currency)] += 1
    if not evidence.item.components:
        return True
    shown = _stated_roles(evidence.item, evidence.spans_of("components"))
    stated = _stated_roles(evidence.item, [s for c in evidence.cites for s in c.spans])
    withheld = Counter(r for r in stated.elements() if r[0] == "withholding")
    claimed = Counter(r for r in needed.elements() if r[0] == "withholding")
    return needed <= shown and withheld == claimed


def _stated_roles(item: DraftItem, spans: Sequence[_Span]) -> Counter[_RoleAmount]:
    """The role amounts the spans state, each number once however many quote
    it."""
    stated: dict[tuple[str, int], _RoleAmount] = {}
    for span in spans:
        for at, role_amount in _role_amounts(item, span):
            stated[(span.source.fragment.ref, at)] = role_amount
    return Counter(stated.values())


# A role, the magnitude its number shows, or ``None`` if none can be told, and
# its currency.
type _RoleAmount = tuple[str, Decimal | None, str | None]


def _role_amounts(item: DraftItem, span: _Span) -> list[tuple[int, _RoleAmount]]:
    """What the span states of a gross or a withholding, with where its number
    stands: each clause of the role it holds, with the number's magnitude and
    currency, or with ``None`` for a number no other role claims anywhere in the
    fragment that can't be told: unreadable, of an unclear sign, a rate, stored
    otherwise, or claimed by another role too. A clause stated unclearly still
    states its role."""
    source = span.source
    clauses = _clauses_by_role(item, source)
    claims = _claims(clauses)
    found: dict[int, _RoleAmount] = {}
    for role in ("gross", "withholding"):
        for clause in clauses.get(role, []):
            if not span.holds(clause.word_start, clause.amount_end):
                continue
            reading = clause.reading
            at = clause.word_start if reading is None else reading.start
            unclear: _RoleAmount = (role, None, _UNCLEAR_CURRENCY)
            if reading is None or claims[reading.start] != {role}:
                found.setdefault(at, unclear)
                continue
            # A gross is shown positive, a withholding with either clear sign.
            clear = (
                reading.negative is False
                if role == "gross"
                else reading.negative is not None
            )
            if (
                clear
                and not source.is_rate(reading)
                and source.shows_as_stored(reading)
            ):
                currency = _clause_currency(source, clause, item)
                found[at] = (role, reading.magnitude, currency)
            else:
                found.setdefault(at, unclear)
    return list(found.items())


def _withheld(item: DraftItem, source: _Source) -> frozenset[int]:
    """Where the numbers stand that the fragment's withholdings claim: for any
    item but a tax withheld, which is its own, none is its amount."""
    if item.type == "tax_withheld":
        return frozenset()
    claims = _claims(_clauses_by_role(item, source))
    return frozenset(at for at, roles in claims.items() if "withholding" in roles)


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
    _components,
    _account_mapped,
)

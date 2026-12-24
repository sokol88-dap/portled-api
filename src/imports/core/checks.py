"""The API's checks of one draft item, and the issues they raise, beside the
extractor's as it reported them (docs/import-pipeline.md#validation-checks).

The checks read only the contract's structured data. The document's text belongs to
the extractor, which alone reads it (ADR-0024): an excerpt is only looked up,
character for character, in the fragments its citation names.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from re import Pattern
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from src.common import errors
from src.common.decimals import STORABLE_DECIMAL_STRING, STORABLE_RATE_STRING
from src.imports.core.currencies import CURRENCIES
from src.imports.core.results import (
    DraftAccount,
    DraftItem,
    DraftSection,
    ExtractorIssue,
    Fragment,
)


class Severity(StrEnum):
    """A blocking issue prevents a clear decision on its item. A warning doesn't."""

    BLOCKING = "blocking"
    WARNING = "warning"


class IssueSource(StrEnum):
    API = "api"
    EXTRACTOR = "extractor"


class IssueCode(StrEnum):
    INVALID_VALUE = "invalid_value"
    CURRENCY_AMBIGUOUS = "currency_ambiguous"
    SIGN_MISMATCH = "sign_mismatch"
    RECONCILIATION_DISCREPANCY = "reconciliation_discrepancy"
    RECONCILIATION_INSUFFICIENT_DATA = "reconciliation_insufficient_data"
    EVIDENCE_MISSING = "evidence_missing"
    ACCOUNT_UNMAPPED = "account_unmapped"
    OCR_CORRECTION_UNCONFIRMED = "ocr_correction_unconfirmed"
    MODEL_RETRY_EXHAUSTED = "model_retry_exhausted"
    AMBIGUOUS_LAYOUT = "ambiguous_layout"


class InvalidValueReason(StrEnum):
    """``detail.reason`` of an ``invalid_value``."""

    SCALE_EXCEEDED = errors.SCALE_EXCEEDED
    INVALID_DATE = errors.INVALID_DATE


SEVERITIES: Final[Mapping[IssueCode, Severity]] = {
    IssueCode.INVALID_VALUE: Severity.BLOCKING,
    IssueCode.CURRENCY_AMBIGUOUS: Severity.BLOCKING,
    IssueCode.SIGN_MISMATCH: Severity.BLOCKING,
    IssueCode.RECONCILIATION_DISCREPANCY: Severity.BLOCKING,
    IssueCode.RECONCILIATION_INSUFFICIENT_DATA: Severity.WARNING,
    IssueCode.EVIDENCE_MISSING: Severity.BLOCKING,
    # Until the owner maps the account at review.
    IssueCode.ACCOUNT_UNMAPPED: Severity.BLOCKING,
    IssueCode.OCR_CORRECTION_UNCONFIRMED: Severity.BLOCKING,
    IssueCode.MODEL_RETRY_EXHAUSTED: Severity.BLOCKING,
    IssueCode.AMBIGUOUS_LAYOUT: Severity.WARNING,
}
# The fields an item can't be decided on without evidence for. The direction and the
# components decide what reconciliation counts.
_MATERIAL_FIELDS: Final = (
    "type",
    "booked_on",
    "value_on",
    "document_date",
    "amount",
    "currency",
    "direction",
    "components",
    "terms",
)
# An item as the document states it: the owner has edited no field of it.
_UNEDITED: Final[frozenset[str]] = frozenset()
# The types whose amount the ledger books one way only. A transfer and an exchange
# have a leg each way, and an item states either.
_DIRECTIONS: Final[Mapping[str, str]] = {
    "cash_in": "in",
    "interest": "in",
    "dividend": "in",
    "sell": "in",
    "cash_out": "out",
    "buy": "out",
    "fee": "out",
    "tax_withheld": "out",
}


class ItemIssue(BaseModel):
    """An issue on a draft item, as ``draft_items.issues`` stores it."""

    model_config = ConfigDict(frozen=True)

    code: IssueCode
    severity: Severity
    source: IssueSource
    fields: tuple[str, ...] = ()
    detail_code: str | None = Field(
        default=None,
        description="The extractor's own diagnostic, for whoever runs it. It has no"
        " list of codes, and isn't meant for a person who reviews the import.",
    )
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
    accounts, and the account refs mapped to one of the owner's accounts."""

    sections: Mapping[str, DraftSection]
    accounts: Mapping[str, DraftAccount]
    mapped_refs: frozenset[str]

    def currency_of(self, item: DraftItem) -> str | None:
        """The currency of the item's section, or else of its account."""
        section = self.sections.get(item.section_ref or "")
        if section is not None and section.currency is not None:
            return section.currency
        account = self.accounts.get(item.account_ref or "")
        return None if account is None else account.currency


@dataclass(frozen=True, slots=True)
class Counted:
    """What reconciliation may count of an item: its signed amount, its currency,
    and a balance's date. Each is ``None`` when it can't be counted."""

    signed: Decimal | None
    currency: str | None
    balance_on: str | None = None


@dataclass(frozen=True, slots=True)
class _Checked:
    item: DraftItem
    fragments: Mapping[str, Fragment]
    draft: DraftContext
    edited: frozenset[str]


def check_item(
    item: DraftItem,
    fragments: Mapping[str, Fragment],
    draft: DraftContext,
    edited: frozenset[str] = _UNEDITED,
) -> list[ItemIssue]:
    """The extractor's issues on the item, then the API's. ``fragments`` holds every
    fragment the item cites, by its ref. The ``edited`` fields are the owner's own
    statement, not the document's: they need no citation and no context, and they
    settle an issue the extractor raised about them alone."""
    checked = _Checked(item, fragments, draft, edited)
    return [
        *(
            _reported(issue)
            for issue in item.extractor_issues
            if not _is_settled(issue, edited)
        ),
        *(issue for check in _CHECKS for issue in check(checked)),
    ]


def _is_settled(issue: ExtractorIssue, edited: frozenset[str]) -> bool:
    """Whether the owner has stated every field the issue names. One field left as
    extracted, or none named, leaves the whole issue open."""
    return bool(issue.fields) and edited.issuperset(issue.fields)


def counted(
    item: DraftItem, draft: DraftContext, edited: frozenset[str] = _UNEDITED
) -> Counted:
    """What reconciliation may count of the item. The extractor's issues on it
    change nothing here."""
    currency = None if _is_currency_ambiguous(item, draft, edited) else item.currency
    return Counted(_signed(item), currency, _balance_on(item))


def _signed(item: DraftItem) -> Decimal | None:
    """An operation moves its amount's magnitude by its direction, and never
    without one. A balance keeps the sign it states. An amount NUMERIC(38,18) can't
    hold is never summed, so no sum overflows or rounds."""
    if item.amount is None or not STORABLE_DECIMAL_STRING.fullmatch(item.amount):
        return None
    amount = Decimal(item.amount)
    if item.kind == "balance_snapshot":
        return amount
    if item.kind != "operation" or item.direction is None:
        return None
    magnitude = amount.copy_abs()
    return magnitude if item.direction == "in" else magnitude.copy_negate()


def _balance_on(item: DraftItem) -> str | None:
    day = item.booked_on
    if item.kind != "balance_snapshot" or calendar_date(day) is None:
        return None
    return day


def calendar_date(stated: str | None) -> date | None:
    """The day ``stated`` names, if it is one: the contract's pattern also lets
    2026-02-30 through."""
    if stated is None:
        return None
    try:
        return date.fromisoformat(stated)
    except ValueError:
        return None


def _evidence_missing(checked: _Checked) -> list[ItemIssue]:
    missing = tuple(
        name
        for name in _MATERIAL_FIELDS
        if name not in checked.edited
        and getattr(checked.item, name)
        and not _has_evidence(checked, name)
    )
    return [api_issue(IssueCode.EVIDENCE_MISSING, missing)] if missing else []


def _has_evidence(checked: _Checked, field: str) -> bool:
    """Whether a citation names the field and one of its fragments holds its
    excerpt word for word. No two fragments are ever joined."""
    return any(
        cite.excerpt in checked.fragments[ref].text
        for cite in checked.item.evidence
        if field in cite.fields
        for ref in cite.fragment_refs
    )


def _invalid_values(checked: _Checked) -> list[ItemIssue]:
    """One issue for each reason, which names every field at fault."""
    found = (
        (InvalidValueReason.SCALE_EXCEEDED, _fields_beyond_their_columns(checked.item)),
        (InvalidValueReason.INVALID_DATE, _fields_of_no_calendar_date(checked.item)),
    )
    return [
        api_issue(IssueCode.INVALID_VALUE, fields, {"reason": reason})
        for reason, fields in found
        if fields
    ]


def _fields_beyond_their_columns(item: DraftItem) -> tuple[str, ...]:
    payments = [] if item.terms is None else item.terms.expected_payments
    rate = None if item.terms is None else item.terms.rate
    numbers: list[tuple[str, str | None, Pattern[str]]] = [
        ("amount", item.amount, STORABLE_DECIMAL_STRING),
        ("quantity", item.quantity, STORABLE_DECIMAL_STRING),
        ("price", item.price, STORABLE_DECIMAL_STRING),
        *(("components", c.amount, STORABLE_DECIMAL_STRING) for c in item.components),
        ("terms", rate, STORABLE_RATE_STRING),
        *(("terms", p.amount, STORABLE_DECIMAL_STRING) for p in payments),
    ]
    return _each_once(
        field
        for field, written, storable in numbers
        if written is not None and not storable.fullmatch(written)
    )


def _fields_of_no_calendar_date(item: DraftItem) -> tuple[str, ...]:
    dates = [
        ("booked_on", item.booked_on),
        ("value_on", item.value_on),
        ("document_date", item.document_date),
    ]
    if item.terms is not None:
        dates += [
            ("terms", item.terms.effective_on),
            ("terms", item.terms.maturity_on),
            *(("terms", payment.due_on) for payment in item.terms.expected_payments),
        ]
    return _each_once(
        field
        for field, stated in dates
        if stated is not None and calendar_date(stated) is None
    )


def _each_once(fields: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(fields))


def _currency(checked: _Checked) -> list[ItemIssue]:
    item = checked.item
    payments = [] if item.terms is None else item.terms.expected_payments
    ambiguous = (
        ("currency", _is_currency_ambiguous(item, checked.draft, checked.edited)),
        ("components", any(c.currency not in CURRENCIES for c in item.components)),
        ("terms", any(p.currency not in CURRENCIES for p in payments)),
    )
    fields = tuple(field for field, is_ambiguous in ambiguous if is_ambiguous)
    return [api_issue(IssueCode.CURRENCY_AMBIGUOUS, fields)] if fields else []


def _is_currency_ambiguous(
    item: DraftItem, draft: DraftContext, edited: frozenset[str]
) -> bool:
    """An amount without a currency, a code that is no currency's, or one that
    conflicts with the item's context, unless the owner stated it."""
    if item.currency is None:
        return item.amount is not None
    if item.currency not in CURRENCIES:
        return True
    context = draft.currency_of(item)
    return "currency" not in edited and context not in (None, item.currency)


def _sign(checked: _Checked) -> list[ItemIssue]:
    """An operation's direction against its type, and against its amount's sign."""
    item = checked.item
    if item.kind != "operation" or item.direction is None:
        return []
    if books_against_its_type(item):
        return [api_issue(IssueCode.SIGN_MISMATCH, ("type", "direction"))]
    if item.direction == "in" and item.amount is not None and Decimal(item.amount) < 0:
        return [api_issue(IssueCode.SIGN_MISMATCH, ("direction",))]
    return []


def books_against_its_type(item: DraftItem) -> bool:
    """Whether the item states a direction that the ledger never books its type
    in."""
    return item.direction not in (
        None,
        _DIRECTIONS.get(item.type or "", item.direction),
    )


def _account_mapped(checked: _Checked) -> list[ItemIssue]:
    if checked.item.account_ref in checked.draft.mapped_refs:
        return []
    return [api_issue(IssueCode.ACCOUNT_UNMAPPED, ("account_ref",))]


# In the order their issues are listed on an item.
_CHECKS: Final[tuple[Callable[[_Checked], list[ItemIssue]], ...]] = (
    _evidence_missing,
    _invalid_values,
    _currency,
    _sign,
    _account_mapped,
)

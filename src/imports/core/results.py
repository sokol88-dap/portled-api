"""The extraction results of docs/contracts/document-extraction-v1.yaml: a chunk's
``ChunkResult`` and a ``CompleteRequest``, field for field, and how the saved chunks
of an attempt merge into one draft (docs/import-pipeline.md#extraction-results-and-
checkpoints).

The models accept exactly what the contract's schemas accept, as the contract tests
check in both directions. What a schema can't say, such as the order of item
numbers or which fragment a ref names, ``chunk_problems`` checks.
"""

from collections.abc import Collection, Iterator
from dataclasses import dataclass
from typing import Annotated, Final, Literal, cast
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StringConstraints,
    field_validator,
)

from src.common.errors import (
    CHUNK_NO_MISMATCH,
    DUPLICATE_FRAGMENT_REF,
    DUPLICATE_ITEM_NO,
    ITEM_NUMBERS_NOT_CONTIGUOUS,
    MISSING,
    UNKNOWN_FRAGMENT_REF,
)

# The v1 limits, the defaults of the contract's ``Limits``.
CHUNK_REQUEST_BYTES: Final = 2_097_152
OTHER_REQUEST_BYTES: Final = 65_536
FRAGMENTS_PER_CHUNK: Final = 2000
ITEMS_PER_CHUNK: Final = 500
FRAGMENT_TEXT_CHARS: Final = 4000
EXCERPT_CHARS: Final = 1000
EVIDENCE_PER_ITEM: Final = 10
CHUNKS_PER_ATTEMPT: Final = 1000

Ref = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")]
CurrencyCode = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
# The pattern admits a day no calendar has, which the checks flag for review.
Date = Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
DecimalString = Annotated[str, StringConstraints(pattern=r"^-?[0-9]+(\.[0-9]+)?$")]
Code = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
Locator = Annotated[str, StringConstraints(min_length=1, max_length=200)]
Count = Annotated[StrictInt, Field(ge=0)]
# A page or a row. The contract sets no maximum, but its column is an INTEGER.
Position = Annotated[StrictInt, Field(ge=1, le=2_147_483_647)]
type ItemField = Literal[
    "kind",
    "type",
    "account_ref",
    "counter_account_ref",
    "booked_on",
    "value_on",
    "document_date",
    "amount",
    "currency",
    "asset_hint",
    "quantity",
    "price",
    "direction",
    "balance_role",
    "external_id",
    "components",
    "terms",
]


ItemKind = Literal["operation", "balance_snapshot", "contract_terms", "unclassified"]
ItemType = Literal[
    "cash_in",
    "cash_out",
    "transfer",
    "fx",
    "buy",
    "sell",
    "interest",
    "dividend",
    "fee",
    "tax_withheld",
    "restrict",
    "release",
]
Direction = Literal["in", "out"]
BalanceRole = Literal["opening", "closing"]


def _each_once(fields: list[ItemField]) -> list[ItemField]:
    if len(set(fields)) != len(fields):
        raise ValueError("Name each field once.")
    return fields


def refuse_unstorable_text(value: object) -> None:
    """Refuse text, or a list of text, with a NUL character, which PostgreSQL can't
    store in text or jsonb. The contract allows it, so the API refuses it here
    rather than failing to save it."""
    texts = cast(list[object], value) if isinstance(value, list) else [value]
    if any(isinstance(text, str) and "\x00" in text for text in texts):
        raise ValueError("The text holds a NUL character, which can't be stored.")


class ContractModel(BaseModel):
    """A schema of the contract, which refuses fields it doesn't know, and text the
    database can't store."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    @field_validator("*")
    @classmethod
    def _storable(cls, value: object) -> object:
        refuse_unstorable_text(value)
        return value


class ColumnMeaning(ContractModel):
    column: Annotated[str, StringConstraints(max_length=64)]
    meaning: Literal[
        "booked_on",
        "value_on",
        "description",
        "amount",
        "debit",
        "credit",
        "currency",
        "balance",
        "quantity",
        "price",
        "external_id",
        "counterparty",
        "other",
    ]


class NumberConvention(ContractModel):
    decimal_separator: Literal[".", ","]
    thousands_separator: Literal[",", ".", " ", "'"] | None
    negative_style: Literal[
        "minus_sign", "parentheses", "debit_credit_columns", "trailing_minus"
    ]


class DateConvention(ContractModel):
    order: Literal["DMY", "MDY", "YMD"]
    separator: Literal[".", "/", "-", " "] | None


class CarryContext(ContractModel):
    """What the next chunk needs to know from the previous ones."""

    section_ref: Ref | None
    account_ref: Ref | None
    currency: CurrencyCode | None
    column_meanings: Annotated[list[ColumnMeaning], Field(max_length=100)]
    account_refs_seen: Annotated[list[Ref], Field(max_length=200)]
    number_convention: NumberConvention
    date_convention: DateConvention


class BoundingBox(ContractModel):
    x0: DecimalString
    y0: DecimalString
    x1: DecimalString
    y1: DecimalString


class Cell(ContractModel):
    cell: Annotated[str, StringConstraints(pattern=r"^[A-Z]{1,3}[0-9]{1,7}$")]
    value: Annotated[str, StringConstraints(max_length=1000)]
    value_type: Literal["number", "text", "date", "boolean", "empty"]
    number_format: Annotated[str, StringConstraints(max_length=100)] | None = None


class Fragment(ContractModel):
    """A citable unit of the document."""

    ref: Ref
    kind: Literal["cells", "rows", "text", "table_row"]
    locator: Locator
    page: Position | None = None
    bbox: BoundingBox | None = None
    sheet: Annotated[str, StringConstraints(max_length=128)] | None = None
    cell_range: (
        Annotated[
            str,
            StringConstraints(
                pattern=r"^[A-Z]{1,3}[0-9]{1,7}(:[A-Z]{1,3}[0-9]{1,7})?$"
            ),
        ]
        | None
    ) = None
    row_start: Position | None = None
    row_end: Position | None = None
    text: Annotated[str, StringConstraints(max_length=FRAGMENT_TEXT_CHARS)]
    cells: Annotated[list[Cell], Field(max_length=200)] = []
    ocr: StrictBool
    ocr_confidence_pct: Annotated[StrictInt, Field(ge=0, le=100)] | None = None


class DraftSection(ContractModel):
    """A part of the document about some accounts, which may span chunks."""

    ref: Ref
    title: Annotated[str, StringConstraints(max_length=200)] | None = None
    account_refs: Annotated[list[Ref], Field(max_length=50)]
    currency: CurrencyCode | None = None
    period_start: Date | None = None
    period_end: Date | None = None


class DraftAccount(ContractModel):
    """An account as the document names it."""

    ref: Ref
    label: Annotated[str, StringConstraints(max_length=200)] | None = None
    number_tail: (
        Annotated[str, StringConstraints(pattern=r"^[0-9A-Za-z]{1,4}$")] | None
    ) = None
    currency: CurrencyCode | None = None
    institution_hint: Annotated[str, StringConstraints(max_length=200)] | None = None
    suggested_account_id: UUID | None = None


class DraftComponent(ContractModel):
    component: Literal["gross", "withholding", "fee"]
    amount: DecimalString
    currency: CurrencyCode


class DraftExpectedPayment(ContractModel):
    due_on: Date
    amount: DecimalString
    currency: CurrencyCode
    kind: Literal["interest", "principal"]


class DraftTerms(ContractModel):
    effective_on: Date | None = None
    maturity_on: Date | None = None
    rate: DecimalString | None = None
    rate_unit: Literal["percent_per_year"] | None = None
    compounding: Literal["none", "daily", "monthly", "quarterly", "annually"] | None = (
        None
    )
    top_ups: Annotated[str, StringConstraints(max_length=200)] | None = None
    renewal: Literal["none", "automatic"] | None = None
    early_withdrawal: Literal["allowed", "with_penalty", "not_allowed"] | None = None
    expected_payments: Annotated[list[DraftExpectedPayment], Field(max_length=50)] = []


class EvidenceCite(ContractModel):
    """The fragments that support some of an item's fields, with their verbatim
    text."""

    fields: Annotated[list[ItemField], Field(min_length=1), AfterValidator(_each_once)]
    fragment_refs: Annotated[list[Ref], Field(min_length=1, max_length=10)]
    excerpt: Annotated[str, StringConstraints(min_length=1, max_length=EXCERPT_CHARS)]


class ExtractorIssue(ContractModel):
    code: Literal[
        "ocr_correction_unconfirmed", "model_retry_exhausted", "ambiguous_layout"
    ]
    fields: list[Annotated[str, StringConstraints(max_length=64)]]
    detail_code: Code | None = None


class DraftItem(ContractModel):
    """One proposed fact, permissive on purpose."""

    item_no: Annotated[StrictInt, Field(ge=1, le=ITEMS_PER_CHUNK)]
    section_ref: Ref | None = None
    kind: ItemKind
    type: ItemType | None = None
    account_ref: Ref | None = None
    counter_account_ref: Ref | None = None
    booked_on: Date | None = None
    value_on: Date | None = None
    document_date: Date | None = None
    amount: DecimalString | None = None
    currency: CurrencyCode | None = None
    asset_hint: Annotated[str, StringConstraints(max_length=200)] | None = None
    quantity: DecimalString | None = None
    price: DecimalString | None = None
    direction: Direction | None = None
    balance_role: BalanceRole | None = None
    external_id: Annotated[str, StringConstraints(max_length=200)] | None = None
    description: Annotated[str, StringConstraints(max_length=500)] | None = None
    components: Annotated[list[DraftComponent], Field(max_length=10)] = []
    terms: DraftTerms | None = None
    reason: Annotated[str, StringConstraints(max_length=500)] | None = None
    evidence: Annotated[
        list[EvidenceCite], Field(min_length=1, max_length=EVIDENCE_PER_ITEM)
    ]
    extractor_issues: Annotated[list[ExtractorIssue], Field(max_length=20)] = []


class SkippedRegion(ContractModel):
    locator: Locator
    reason: Literal[
        "unreadable", "image_without_text", "unsupported_object", "outside_tables"
    ]


class Usage(ContractModel):
    input_tokens: Count
    output_tokens: Count
    cache_read_input_tokens: Count
    cache_creation_input_tokens: Count
    model_requests: Count
    duration_ms: Count


class ChunkResult(ContractModel):
    """One chunk's results, with the fragments it cites."""

    attempt_id: UUID
    chunk_no: Annotated[StrictInt, Field(ge=1, le=CHUNKS_PER_ATTEMPT)]
    locator: Locator
    carry_out: CarryContext
    fragments: Annotated[list[Fragment], Field(max_length=FRAGMENTS_PER_CHUNK)]
    sections: Annotated[list[DraftSection], Field(max_length=200)]
    accounts: Annotated[list[DraftAccount], Field(max_length=200)]
    items: Annotated[list[DraftItem], Field(max_length=ITEMS_PER_CHUNK)]
    skipped_regions: Annotated[list[SkippedRegion], Field(max_length=500)]
    usage: Usage


class Period(ContractModel):
    start: Date
    end: Date


class DocumentSummary(ContractModel):
    detected_format: Literal["csv", "xls", "xlsx", "pdf"]
    language: Annotated[str, StringConstraints(pattern=r"^[a-z]{2}$")] | None = None
    institution_hint: Annotated[str, StringConstraints(max_length=200)] | None = None
    period: Period | None = None


class Coverage(ContractModel):
    units_total: Count
    units_read: Count
    units_extracted: Count
    skipped_regions: Count


class CompleteRequest(ContractModel):
    attempt_id: UUID
    chunk_count: Annotated[StrictInt, Field(ge=1, le=CHUNKS_PER_ATTEMPT)]
    document: DocumentSummary
    coverage: Coverage
    usage: Usage


def chunk_problems(
    chunk: ChunkResult, chunk_no: int, earlier_refs: Collection[str]
) -> list[tuple[str, str]]:
    """Each field of ``chunk`` at fault, as ``(dotted path, reason)``, when it is
    saved as chunk ``chunk_no`` of an attempt whose earlier chunks hold the
    fragments ``earlier_refs``. Those of ``refs_named(chunk)`` are enough."""
    problems: list[tuple[str, str]] = []
    if chunk.chunk_no != chunk_no:
        problems.append(("chunk_no", CHUNK_NO_MISMATCH))
    known = set(earlier_refs)
    for index, fragment in enumerate(chunk.fragments):
        if fragment.ref in known:
            problems.append((f"fragments.{index}.ref", DUPLICATE_FRAGMENT_REF))
        known.add(fragment.ref)
    numbers: set[int] = set()
    in_order = True
    for index, item in enumerate(chunk.items):
        # Only the first item out of place, not every one after it.
        if item.item_no in numbers:
            problems.append((f"items.{index}.item_no", DUPLICATE_ITEM_NO))
            in_order = False
        elif in_order and item.item_no != index + 1:
            problems.append((f"items.{index}.item_no", ITEM_NUMBERS_NOT_CONTIGUOUS))
            in_order = False
        numbers.add(item.item_no)
        # The contract requires a reason for an unclassified item: the owner sees it.
        if item.kind == "unclassified" and not (item.reason or "").strip():
            problems.append((f"items.{index}.reason", MISSING))
        problems += [
            (f"items.{index}.{path}", UNKNOWN_FRAGMENT_REF)
            for path, ref in _cited(item)
            if ref not in known
        ]
    return problems


def refs_named(chunk: ChunkResult) -> set[str]:
    """The fragment refs the chunk defines or cites: the only earlier ones its
    checks need."""
    return {fragment.ref for fragment in chunk.fragments} | {
        ref for item in chunk.items for _, ref in _cited(item)
    }


def _cited(item: DraftItem) -> Iterator[tuple[str, str]]:
    for cite_index, cite in enumerate(item.evidence):
        for ref_index, ref in enumerate(cite.fragment_refs):
            yield f"evidence.{cite_index}.fragment_refs.{ref_index}", ref


class ChunkDraft(ContractModel):
    """What a saved chunk adds to the draft, without its fragments."""

    chunk_no: int
    sections: list[DraftSection]
    accounts: list[DraftAccount]
    items: list[DraftItem]


@dataclass(frozen=True, slots=True)
class Evidence:
    """What one fragment supports of an item, with the text that supports it.
    ``excerpt`` is ``None`` when the item cited the fragment with other excerpts
    for other fields: then the fragment's whole text supports them."""

    fragment_ref: str
    fields: tuple[str, ...]
    excerpt: str | None


@dataclass(frozen=True, slots=True)
class MergedItem:
    """An item numbered across the attempt, by chunk and then by its place. One the
    owner has edited holds the edited values, with the names of its ``edited``
    fields, and is still what was ``extracted`` as well."""

    seq: int
    chunk_no: int
    item: DraftItem
    evidence: tuple[Evidence, ...]
    edited: frozenset[str] = frozenset()
    extracted: DraftItem | None = None


class DraftMerge:
    """An attempt's chunks merged into one draft, fed one at a time and in order,
    so a large attempt is never all in memory. A section or an account that
    several chunks name keeps the latest value of each field that isn't null, and
    a section the account refs of all of them."""

    def __init__(self) -> None:
        self._sections: dict[str, DraftSection] = {}
        self._accounts: dict[str, DraftAccount] = {}
        self._items = 0

    @property
    def sections(self) -> tuple[DraftSection, ...]:
        return tuple(self._sections.values())

    @property
    def accounts(self) -> tuple[DraftAccount, ...]:
        return tuple(self._accounts.values())

    def add(self, chunk: ChunkDraft) -> tuple[MergedItem, ...]:
        """The next chunk, and its items, numbered after the earlier ones."""
        for section in chunk.sections:
            earlier = self._sections.get(section.ref)
            self._sections[section.ref] = (
                section if earlier is None else _merged_section(earlier, section)
            )
        for account in chunk.accounts:
            earlier_account = self._accounts.get(account.ref)
            self._accounts[account.ref] = (
                account
                if earlier_account is None
                else _latest_values(earlier_account, account)
            )
        merged = numbered(chunk, self._items)
        self._items += len(merged)
        return merged


def numbered(chunk: ChunkDraft, earlier: int) -> tuple[MergedItem, ...]:
    """The chunk's items, numbered after the ``earlier`` items of the attempt."""
    return tuple(
        MergedItem(earlier + offset, chunk.chunk_no, item, evidence_of(item))
        for offset, item in enumerate(chunk.items, start=1)
    )


def evidence_of(item: DraftItem) -> tuple[Evidence, ...]:
    """One piece of evidence per fragment the item cites, which supports the
    fields of every citation of it. Its excerpt is theirs while they agree."""
    by_ref: dict[str, Evidence] = {}
    for cite in item.evidence:
        for ref in cite.fragment_refs:
            earlier = by_ref.get(ref, Evidence(ref, (), cite.excerpt))
            fields = earlier.fields + tuple(
                name for name in cite.fields if name not in earlier.fields
            )
            excerpt = earlier.excerpt if earlier.excerpt == cite.excerpt else None
            by_ref[ref] = Evidence(ref, fields, excerpt)
    return tuple(by_ref.values())


def _merged_section(earlier: DraftSection, later: DraftSection) -> DraftSection:
    merged = _latest_values(earlier, later)
    account_refs = list(dict.fromkeys([*earlier.account_refs, *later.account_refs]))
    return merged.model_copy(update={"account_refs": account_refs})


def _latest_values[Named: ContractModel](earlier: Named, later: Named) -> Named:
    stated = {name: value for name, value in later if value is not None}
    return earlier.model_copy(update=stated)

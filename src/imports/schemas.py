"""Wire models of uploads and imports (docs/api.md#documents-and-review)."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    MISSING,
    AfterValidator,
    BaseModel,
    Field,
    JsonValue,
    StringConstraints,
)
from pydantic_core import PydanticCustomError

from src.api.pagination import DEFAULT_LIMIT, MAX_LIMIT
from src.api.schemas import (
    CurrencyCode,
    Date,
    DecimalStr,
    RateStr,
    RequestModel,
    UtcTimestamp,
)
from src.common.errors import UNKNOWN_CURRENCY
from src.common.ordering import SortOrder
from src.imports.core.checks import ItemIssue
from src.imports.core.currencies import CURRENCIES
from src.imports.core.matching import Candidate, ProposedDecision
from src.imports.core.results import (
    BalanceRole,
    Direction,
    DraftComponent,
    DraftTerms,
    ItemKind,
    ItemType,
    Ref,
)
from src.imports.core.review import ItemStatus
from src.imports.core.stages import ImportStage

# ISO 639-1, as the extraction contract takes it.
Language = Annotated[str, StringConstraints(pattern=r"^[a-z]{2}$")]


class UploadForm(RequestModel):
    """The fields sent with the file. Both are hints for the extraction."""

    account_id: UUID | None = None
    language: Language | None = None


class ImportAccepted(BaseModel):
    """The import made for an upload, or to be extracted again, which waits in the
    queue."""

    import_id: UUID
    stage: ImportStage


class ImportProgress(BaseModel):
    chunks_saved: int = Field(
        description="The chunks of the current extraction attempt saved so far."
    )


class CommitResult(BaseModel):
    """How many items a commit created, linked and skipped. Both legs of a joined
    pair count."""

    created: int
    linked: int
    skipped: int


class Committed(CommitResult):
    """What a commit did, with the IDs of the records it created, in the order they
    were posted. A linked record isn't among them."""

    operation_ids: list[UUID]
    snapshot_ids: list[UUID]
    terms_ids: list[UUID]


class CommitRequest(RequestModel):
    """The commit of the import as it was reviewed at ``expected_revision``."""

    expected_revision: int = Field(
        ge=1, description="The import's current revision, from GET /imports/{id}."
    )


class ReextractRequest(RequestModel):
    """Another extraction of the import as it was reviewed at
    ``expected_revision``."""

    expected_revision: int = Field(
        ge=1, description="The import's current revision, from GET /imports/{id}."
    )


class Import(BaseModel):
    id: UUID
    stage: ImportStage
    revision: int = Field(
        description="Goes up by one with each change of the review, and when the"
        " import has been extracted again. Send it as expected_revision."
    )
    account_id: UUID | None
    language: str | None
    original_filename: str
    size_bytes: int
    duplicate_of_id: UUID | None = Field(
        description="The owner's earliest import of the same file, if any."
    )
    failure_reason: str | None
    failure_detail: str | None = Field(
        description="What the owner can do about the failure."
    )
    committed_at: UtcTimestamp | None
    commit_result: CommitResult | None = Field(
        description="Null until it is committed."
    )
    queued_at: UtcTimestamp
    file_url: str
    progress: ImportProgress


class ImportFilters(RequestModel):
    """The query string of the import list. A filter left out matches every import."""

    account_id: UUID | None = None
    stage: ImportStage | None = None
    order: SortOrder = Field(
        default="asc",
        description="By queued_at, then ID, both ascending or both descending. A"
        " cursor goes on only in the order it was given in.",
    )
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)
    cursor: str | None = None


class ItemFilters(RequestModel):
    """The query string of an import's items. A filter left out matches every item."""

    kind: ItemKind | None = Field(
        default=None, description="The kind as the owner has edited it."
    )
    status: ItemStatus | None = Field(
        default=None,
        description="With withdrawn: the items of the extraction before that the"
        " current one no longer has. No other filter shows them.",
    )
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)
    cursor: str | None = None


class ItemFields(BaseModel):
    """What the extractor stated, as it stated it. A value here may be invalid, such
    as a date no calendar has: an ``invalid_value`` issue then names it."""

    kind: ItemKind
    type: ItemType | None
    account_ref: str | None
    counter_account_ref: str | None = None
    booked_on: str | None = None
    value_on: str | None = None
    document_date: str | None = None
    amount: str | None = None
    currency: str | None = None
    asset_hint: str | None = None
    quantity: str | None = None
    price: str | None = None
    direction: Direction | None = None
    balance_role: BalanceRole | None = None
    external_id: str | None = None
    description: str | None = None
    components: list[DraftComponent] = []
    terms: DraftTerms | None = None
    reason: str | None = Field(
        default=None, description="Why the extractor left the item unclassified."
    )


class AccountMapping(BaseModel):
    """An account as the import names it, and the owner's account it stands for."""

    ref: str
    label: str | None
    account_id: UUID | None = Field(description="Null until it is mapped.")


class Evidence(BaseModel):
    """What one fragment of the document supports of the item."""

    fields: list[str]
    excerpt: str
    locator: str
    page: int | None
    bbox: dict[str, str] | None
    sheet: str | None
    cell_range: str | None
    row_start: int | None
    row_end: int | None


class ItemDecision(BaseModel):
    """The owner's decision, or the proposal that the commit accepted for them at
    ``decided_revision``. ``with_item_id`` is the other leg of a joined pair, which
    has the same one."""

    decision: Literal["create", "link", "skip"]
    target_id: UUID | None
    with_item_id: UUID | None
    reason: str | None
    adopt_as_opening: bool
    decided_revision: int


class Item(BaseModel):
    """A draft item of the import's current extraction, or one of the extraction
    before that is ``withdrawn``."""

    id: UUID
    seq: int = Field(description="Its place in the document, from 1.")
    status: ItemStatus
    fields: ItemFields
    edits: dict[str, JsonValue] = Field(
        description="The fields the owner edited, with their new values. Null is a"
        " field the owner cleared."
    )
    account: AccountMapping | None
    counter_account: AccountMapping | None
    evidence: list[Evidence]
    issues: list[ItemIssue]
    candidates: list[Candidate]
    proposal: ProposedDecision | None
    decision: ItemDecision | None
    changed_since_revision: int | None = Field(
        description="Set when extracting the import again changed the item, or the"
        " leg it was joined to, since this revision, and cleared its decision, or"
        " may have brought back an item withdrawn before. The commit takes no"
        " proposal for it: it needs the owner's decision."
    )


class ReviewedItem(BaseModel):
    """An accepted change: the import's new revision, the item, and every other
    item the change affected, in the document's order."""

    revision: int
    item: Item
    affected: list[Item]


def _known(code: str) -> str:
    if code not in CURRENCIES:
        raise PydanticCustomError(UNKNOWN_CURRENCY, "Send an ISO 4217 currency code.")
    return code


KnownCurrency = Annotated[CurrencyCode, AfterValidator(_known)]
# The contract's limits of a name, and no NUL character, which PostgreSQL can't store.
Name = Annotated[
    str, StringConstraints(min_length=1, max_length=200, pattern=r"^[^\x00]*$")
]
SkipReason = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=500, pattern=r"^[^\x00]*$"
    ),
]


class EditedComponent(RequestModel):
    component: Literal["gross", "withholding", "fee"]
    amount: DecimalStr
    currency: KnownCurrency


class EditedPayment(RequestModel):
    due_on: Date
    amount: DecimalStr
    currency: KnownCurrency
    kind: Literal["interest", "principal"]


class EditedTerms(RequestModel):
    """The whole terms, which replace the extracted ones."""

    effective_on: Date | None = None
    maturity_on: Date | None = None
    rate: RateStr | None = None
    rate_unit: Literal["percent_per_year"] | None = None
    compounding: Literal["none", "daily", "monthly", "quarterly", "annually"] | None = (
        None
    )
    top_ups: Name | None = None
    renewal: Literal["none", "automatic"] | None = None
    early_withdrawal: Literal["allowed", "with_penalty", "not_allowed"] | None = None
    expected_payments: list[EditedPayment] = Field(default=[], max_length=50)


class ItemEdits(RequestModel):
    """The fields to correct. A field left out keeps its value and any earlier edit
    of it. Null clears a field. The extracted value sent again confirms it."""

    kind: ItemKind | MISSING = MISSING
    type: ItemType | None | MISSING = MISSING
    account_ref: Ref | None | MISSING = Field(
        default=MISSING, description="Another account the import names."
    )
    counter_account_ref: Ref | None | MISSING = Field(
        default=MISSING, description="Another account the import names."
    )
    counter_account_id: UUID | MISSING = Field(
        default=MISSING,
        description="The owner's account on the other side of a transfer or an"
        " exchange, whether or not the document names it. Sets"
        " counter_account_ref.",
    )
    booked_on: Date | None | MISSING = MISSING
    value_on: Date | None | MISSING = MISSING
    document_date: Date | None | MISSING = MISSING
    amount: DecimalStr | None | MISSING = MISSING
    currency: KnownCurrency | None | MISSING = MISSING
    asset_hint: Name | None | MISSING = MISSING
    quantity: DecimalStr | None | MISSING = MISSING
    price: DecimalStr | None | MISSING = MISSING
    direction: Direction | None | MISSING = MISSING
    balance_role: BalanceRole | None | MISSING = MISSING
    external_id: Name | None | MISSING = MISSING
    components: (
        Annotated[list[EditedComponent], Field(max_length=10)] | None | MISSING
    ) = MISSING
    terms: EditedTerms | None | MISSING = MISSING


class ItemChange(RequestModel):
    """A change of the review: any of edits, an account mapping and a decision."""

    expected_revision: Annotated[int, Field(ge=1)] | MISSING = Field(
        default=MISSING, description="The import's revision the change is based on."
    )
    edits: ItemEdits | MISSING = MISSING
    account_id: UUID | MISSING = Field(
        default=MISSING,
        description="The owner's account that the item's account_ref stands for, in"
        " the whole import.",
    )
    decision: Literal["create", "link", "skip"] | MISSING = MISSING
    target_id: UUID | MISSING = Field(
        default=MISSING,
        description="With link: the operation, balance snapshot or deposit terms"
        " that the item states.",
    )
    with_item_id: UUID | None | MISSING = Field(
        default=MISSING,
        description="With create: the other leg of one transfer or exchange. Null,"
        " with any decision, decides the item alone, apart from the leg it is"
        " joined to.",
    )
    reason: SkipReason | MISSING = Field(
        default=MISSING, description="With skip: why the item is left out."
    )
    adopt_as_opening: bool | MISSING = Field(
        default=MISSING,
        description="With create, on a balance: replace the account's opening.",
    )

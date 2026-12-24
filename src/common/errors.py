"""The reason codes of error responses, and the lists of them that the contracts
publish (docs/api.md#reason-codes)."""

from http import HTTPStatus
from typing import Final
from uuid import UUID

INVALID_HOST: Final = "invalid_host"
NOT_AUTHENTICATED: Final = "not_authenticated"
INVALID_TOKEN: Final = "invalid_token"
ACCESS_DENIED: Final = "access_denied"
ACCOUNT_DISABLED: Final = "account_disabled"
VALIDATION_ERROR: Final = "validation_error"
INTERNAL_SERVER_ERROR: Final = "internal_server_error"
IDENTITY_PROVIDER_UNAVAILABLE: Final = "identity_provider_unavailable"
ASSET_IDENTIFIER_EXISTS: Final = "asset_identifier_exists"
IDEMPOTENCY_KEY_REUSED: Final = "idempotency_key_reused"
INSUFFICIENT_QUANTITY: Final = "insufficient_quantity"
LOT_NOT_AVAILABLE: Final = "lot_not_available"
LOT_ALLOCATION_CONFLICT: Final = "lot_allocation_conflict"
OPENING_EXISTS: Final = "opening_exists"
STALE_REVISION: Final = "stale_revision"
ORIGINAL_UNAVAILABLE: Final = "original_unavailable"
FILE_TOO_LARGE: Final = "file_too_large"
OBJECT_STORE_UNAVAILABLE: Final = "object_store_unavailable"
UNSUPPORTED_CONTRACT_VERSION: Final = "unsupported_contract_version"
CLOUD_PROCESSING_DISABLED: Final = "cloud_processing_disabled"
LEASE_LOST: Final = "lease_lost"
ATTEMPT_MISMATCH: Final = "attempt_mismatch"
CHUNK_OUT_OF_ORDER: Final = "chunk_out_of_order"
CHUNK_CONFLICT: Final = "chunk_conflict"
CHUNKS_MISSING: Final = "chunks_missing"
PAYLOAD_TOO_LARGE: Final = "payload_too_large"
IMPORT_NOT_IN_REVIEW: Final = "import_not_in_review"
CANDIDATE_ALREADY_LINKED: Final = "candidate_already_linked"
UNRESOLVED_ITEMS: Final = "unresolved_items"
IMPORT_ALREADY_COMMITTED: Final = "import_already_committed"

MISSING: Final = "missing"
EXTRA_FORBIDDEN: Final = "extra_forbidden"
INVALID_DECIMAL: Final = "invalid_decimal"
SCALE_EXCEEDED: Final = "scale_exceeded"
INVALID_DATE: Final = "invalid_date"
INVALID_CURSOR: Final = "invalid_cursor"
UNKNOWN_CURRENCY: Final = "unknown_currency"
UNKNOWN_COUNTRY: Final = "unknown_country"
OWNER_OVERRIDE_FORBIDDEN: Final = "owner_override_forbidden"
INVALID_ISIN: Final = "invalid_isin"
CLOSED_BEFORE_OPENED: Final = "closed_before_opened"
INSTITUTION_CHANGE_FORBIDDEN: Final = "institution_change_forbidden"
NOT_A_TERM_DEPOSIT: Final = "not_a_term_deposit"
RECEIVED_BEFORE_SENT: Final = "received_before_sent"
SETTLED_BEFORE_TRADED: Final = "settled_before_traded"
NOT_POSITIVE: Final = "not_positive"
DUPLICATE_LOT: Final = "duplicate_lot"
LOTS_EXCEED_QUANTITY: Final = "lots_exceed_quantity"
NOT_BEFORE_OPENING: Final = "not_before_opening"
INVALID_VARIANT: Final = "invalid_variant"
AMBIGUOUS_ASSET: Final = "ambiguous_asset"
ACCOUNT_NOT_OPENED: Final = "account_not_opened"
ACCOUNT_CLOSED: Final = "account_closed"
LEGS_BEFORE_OPENING: Final = "legs_before_opening"
SNAPSHOTS_BEFORE_OPENING: Final = "snapshots_before_opening"
LEGS_AFTER_CLOSING: Final = "legs_after_closing"
SNAPSHOTS_AFTER_CLOSING: Final = "snapshots_after_closing"
SAME_ACCOUNT: Final = "same_account"
FIAT_ASSET: Final = "fiat_asset"
ALREADY_SUPERSEDED: Final = "already_superseded"
BELOW_ZERO: Final = "below_zero"
BREAKDOWN_MISMATCH: Final = "breakdown_mismatch"
IN_TRANSIT_AT_ACCOUNT: Final = "in_transit_at_account"
SAME_CURRENCY: Final = "same_currency"
EMPTY_FILE: Final = "empty_file"
DUPLICATE_JOB_TYPE: Final = "duplicate_job_type"
CHUNK_NO_MISMATCH: Final = "chunk_no_mismatch"
DUPLICATE_FRAGMENT_REF: Final = "duplicate_fragment_ref"
UNKNOWN_FRAGMENT_REF: Final = "unknown_fragment_ref"
DUPLICATE_ITEM_NO: Final = "duplicate_item_no"
ITEM_NUMBERS_NOT_CONTIGUOUS: Final = "item_numbers_not_contiguous"
NOT_APPLICABLE: Final = "not_applicable"
NOT_CLASSIFIED: Final = "not_classified"
NOT_JOINABLE: Final = "not_joinable"
NOT_ACTIVE: Final = "not_active"
UNKNOWN_ACCOUNT_REF: Final = "unknown_account_ref"
UNKNOWN_ASSET: Final = "unknown_asset"
DUPLICATE_TERMS: Final = "duplicate_terms"


def status_reason(status: HTTPStatus) -> str:
    """The reason of an error that the framework raises, named after its status."""
    return status.name.lower()


# What a client of the public API can meet, which its contract lists
# (docs/api.md#the-public-contract). A new code goes into one of these three.
ERROR_REASONS: Final[tuple[str, ...]] = (
    INVALID_HOST,
    status_reason(HTTPStatus.BAD_REQUEST),
    NOT_AUTHENTICATED,
    INVALID_TOKEN,
    ACCESS_DENIED,
    ACCOUNT_DISABLED,
    status_reason(HTTPStatus.NOT_FOUND),
    status_reason(HTTPStatus.METHOD_NOT_ALLOWED),
    IDEMPOTENCY_KEY_REUSED,
    STALE_REVISION,
    INSUFFICIENT_QUANTITY,
    LOT_NOT_AVAILABLE,
    LOT_ALLOCATION_CONFLICT,
    OPENING_EXISTS,
    ASSET_IDENTIFIER_EXISTS,
    IMPORT_NOT_IN_REVIEW,
    UNRESOLVED_ITEMS,
    IMPORT_ALREADY_COMMITTED,
    CANDIDATE_ALREADY_LINKED,
    ORIGINAL_UNAVAILABLE,
    FILE_TOO_LARGE,
    VALIDATION_ERROR,
    INTERNAL_SERVER_ERROR,
    OBJECT_STORE_UNAVAILABLE,
    IDENTITY_PROVIDER_UNAVAILABLE,
)
# Why a field is invalid: the API's own codes, then the types of Pydantic's errors
# that the public request models can give.
FIELD_REASONS: Final[tuple[str, ...]] = (
    MISSING,
    EXTRA_FORBIDDEN,
    INVALID_DECIMAL,
    SCALE_EXCEEDED,
    INVALID_DATE,
    INVALID_CURSOR,
    UNKNOWN_CURRENCY,
    UNKNOWN_COUNTRY,
    OWNER_OVERRIDE_FORBIDDEN,
    INVALID_ISIN,
    CLOSED_BEFORE_OPENED,
    INSTITUTION_CHANGE_FORBIDDEN,
    NOT_A_TERM_DEPOSIT,
    RECEIVED_BEFORE_SENT,
    SETTLED_BEFORE_TRADED,
    NOT_POSITIVE,
    DUPLICATE_LOT,
    LOTS_EXCEED_QUANTITY,
    NOT_BEFORE_OPENING,
    INVALID_VARIANT,
    AMBIGUOUS_ASSET,
    ACCOUNT_NOT_OPENED,
    ACCOUNT_CLOSED,
    LEGS_BEFORE_OPENING,
    SNAPSHOTS_BEFORE_OPENING,
    LEGS_AFTER_CLOSING,
    SNAPSHOTS_AFTER_CLOSING,
    SAME_ACCOUNT,
    FIAT_ASSET,
    ALREADY_SUPERSEDED,
    BELOW_ZERO,
    BREAKDOWN_MISMATCH,
    IN_TRANSIT_AT_ACCOUNT,
    SAME_CURRENCY,
    EMPTY_FILE,
    NOT_APPLICABLE,
    NOT_CLASSIFIED,
    NOT_JOINABLE,
    NOT_ACTIVE,
    UNKNOWN_ACCOUNT_REF,
    UNKNOWN_ASSET,
    DUPLICATE_TERMS,
    "json_invalid",
    "model_attributes_type",
    "string_type",
    "string_unicode",
    "string_too_short",
    "string_too_long",
    "string_pattern_mismatch",
    "int_type",
    "int_parsing",
    "int_parsing_size",
    "int_from_float",
    "finite_number",
    "greater_than_equal",
    "less_than_equal",
    "bool_type",
    "bool_parsing",
    "uuid_type",
    "uuid_parsing",
    "enum",
    "literal_error",
    "list_type",
    "too_long",
    "union_tag_invalid",
    "union_tag_not_found",
)
# The codes of /internal/v1 alone, as an error or of a field. A failed import has
# cloud_processing_disabled too, as its failure_reason.
INTERNAL_REASONS: Final[tuple[str, ...]] = (
    UNSUPPORTED_CONTRACT_VERSION,
    CLOUD_PROCESSING_DISABLED,
    LEASE_LOST,
    ATTEMPT_MISMATCH,
    CHUNK_OUT_OF_ORDER,
    CHUNK_CONFLICT,
    CHUNKS_MISSING,
    PAYLOAD_TOO_LARGE,
    DUPLICATE_JOB_TYPE,
    CHUNK_NO_MISMATCH,
    DUPLICATE_FRAGMENT_REF,
    UNKNOWN_FRAGMENT_REF,
    DUPLICATE_ITEM_NO,
    ITEM_NUMBERS_NOT_CONTIGUOUS,
)


class NotFound(Exception):
    """Missing or another owner's: the row policy makes the two indistinguishable."""


class InvalidFields(Exception):
    """Fields refused by stored data or a ledger rule: ``(dotted path, reason)`` each."""

    def __init__(self, *fields: tuple[str, str]) -> None:
        super().__init__(*(reason for _, reason in fields))
        self.fields = fields


class InvalidField(InvalidFields):
    def __init__(self, path: str, reason: str) -> None:
        super().__init__((path, reason))


class AssetIdentifierExists(Exception):
    def __init__(self, asset_id: UUID) -> None:
        super().__init__(ASSET_IDENTIFIER_EXISTS)
        self.asset_id = asset_id


class IdempotencyKeyReused(Exception):
    """The ``Idempotency-Key`` was sent before with another body."""

    def __init__(self) -> None:
        super().__init__(IDEMPOTENCY_KEY_REUSED)


class ObjectStoreUnavailable(Exception):
    """The object store can't be reached, or refused a call it should take."""

    def __init__(self) -> None:
        super().__init__(OBJECT_STORE_UNAVAILABLE)


class OriginalUnavailable(Exception):
    """The stored original is missing or damaged."""

    def __init__(self) -> None:
        super().__init__(ORIGINAL_UNAVAILABLE)


class LeaseLost(Exception):
    """The request's lease isn't its job's current, live lease. ``lease_status``
    says why: ``expired``, ``superseded``, ``released`` or ``failed``."""

    def __init__(self, lease_status: str) -> None:
        super().__init__(LEASE_LOST)
        self.lease_status = lease_status


class AttemptMismatch(Exception):
    """The request names another attempt than its lease's."""

    def __init__(self) -> None:
        super().__init__(ATTEMPT_MISMATCH)


class ChunkConflict(Exception):
    """A saved chunk was sent again with other content."""

    def __init__(self) -> None:
        super().__init__(CHUNK_CONFLICT)


class ChunkOutOfOrder(Exception):
    """A chunk past the attempt's next one. ``next_chunk_no`` is that one."""

    def __init__(self, next_chunk_no: int) -> None:
        super().__init__(CHUNK_OUT_OF_ORDER)
        self.next_chunk_no = next_chunk_no


class ChunksMissing(Exception):
    """A completion named another number of chunks than are saved."""

    def __init__(self, next_chunk_no: int) -> None:
        super().__init__(CHUNKS_MISSING)
        self.next_chunk_no = next_chunk_no


class CloudProcessingDisabled(Exception):
    """The owner withdrew cloud processing from an external extractor's job, which
    has failed."""

    def __init__(self) -> None:
        super().__init__(CLOUD_PROCESSING_DISABLED)


class ImportNotInReview(Exception):
    """A review change on an import in another stage."""

    def __init__(self) -> None:
        super().__init__(IMPORT_NOT_IN_REVIEW)


class ImportAlreadyCommitted(Exception):
    """A commit of an import that was committed, whatever its ``Idempotency-Key``."""

    def __init__(self) -> None:
        super().__init__(IMPORT_ALREADY_COMMITTED)


class UnresolvedItems(Exception):
    """A commit of draft items that need their owner's decision: ``item_ids``."""

    def __init__(self, item_ids: tuple[UUID, ...]) -> None:
        super().__init__(UNRESOLVED_ITEMS)
        self.item_ids = item_ids


class CandidateAlreadyLinked(Exception):
    """Another item, or joined pair, of the import is linked to the record."""

    def __init__(self) -> None:
        super().__init__(CANDIDATE_ALREADY_LINKED)

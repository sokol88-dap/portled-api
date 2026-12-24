"""What a reported failure does to its job, and when the job is tried again
(docs/import-pipeline.md#jobs-leases-and-retries)."""

from dataclasses import dataclass
from datetime import timedelta
from enum import Enum, StrEnum, auto
from typing import Final

from src.common import errors

# The technical failure the claim counts for a lease that expired with no
# progress. Revision 0019's claim writes it too.
LEASE_EXPIRED: Final = "lease_expired"


class FailureReason(StrEnum):
    """The contract's ``FailureReason``: why the extractor can't go on."""

    UNSUPPORTED_FORMAT = "unsupported_format"
    XLS_IS_HTML = "xls_is_html"
    PASSWORD_PROTECTED = "password_protected"
    CORRUPT_FILE = "corrupt_file"
    EMPTY_DOCUMENT = "empty_document"
    NO_TEXT_AFTER_OCR = "no_text_after_ocr"
    DOCUMENT_TOO_LARGE = "document_too_large"
    MODEL_REFUSED = "model_refused"
    MODEL_UNAVAILABLE = "model_unavailable"
    MODEL_RATE_LIMITED = "model_rate_limited"
    MODEL_OUTPUT_INVALID = "model_output_invalid"
    ORIGINAL_DOWNLOAD_FAILED = "original_download_failed"
    EXTRACTOR_RESOURCE_EXHAUSTED = "extractor_resource_exhausted"
    EXTRACTOR_INTERNAL_ERROR = "extractor_internal_error"
    ORIGINAL_NOT_FOUND = "original_not_found"
    ORIGINAL_CHECKSUM_MISMATCH = "original_checksum_mismatch"


class ImportFailureReason(StrEnum):
    """Why an import failed, as its owner sees it (docs/import-pipeline.md#stages):
    a permanent failure that the extractor reported, or a reason of the API's own.
    The public contract lists them."""

    UNSUPPORTED_FORMAT = FailureReason.UNSUPPORTED_FORMAT
    XLS_IS_HTML = FailureReason.XLS_IS_HTML
    PASSWORD_PROTECTED = FailureReason.PASSWORD_PROTECTED
    CORRUPT_FILE = FailureReason.CORRUPT_FILE
    EMPTY_DOCUMENT = FailureReason.EMPTY_DOCUMENT
    NO_TEXT_AFTER_OCR = FailureReason.NO_TEXT_AFTER_OCR
    DOCUMENT_TOO_LARGE = FailureReason.DOCUMENT_TOO_LARGE
    MODEL_REFUSED = FailureReason.MODEL_REFUSED
    CLOUD_PROCESSING_DISABLED = errors.CLOUD_PROCESSING_DISABLED
    ORIGINAL_UNAVAILABLE = errors.ORIGINAL_UNAVAILABLE
    # Once technical failures reach the limit. Revision 0019's claim writes it too.
    EXTRACTION_RETRIES_EXHAUSTED = "extraction_retries_exhausted"


class FailureClass(Enum):
    """``PERMANENT`` fails the job, ``TECHNICAL`` retries it, and ``ORIGINAL`` has
    the API check the stored object first."""

    PERMANENT = auto()
    TECHNICAL = auto()
    ORIGINAL = auto()


_PERMANENT_DETAILS: Final = {
    FailureReason.UNSUPPORTED_FORMAT: "The file type is not supported. Upload CSV,"
    " XLS, XLSX or PDF.",
    FailureReason.XLS_IS_HTML: "The file is named .xls but contains HTML or"
    " SpreadsheetML. Save it as XLSX or CSV and upload it again.",
    FailureReason.PASSWORD_PROTECTED: "The file is encrypted. Remove the password and"
    " upload it again.",
    FailureReason.CORRUPT_FILE: "The file could not be parsed. Download it from the"
    " institution again.",
    FailureReason.EMPTY_DOCUMENT: "No pages, sheets or rows were found.",
    FailureReason.NO_TEXT_AFTER_OCR: "OCR found no text. Check the scan quality.",
    FailureReason.DOCUMENT_TOO_LARGE: "The document has more pages or rows than one"
    " extraction takes. Split it and upload the parts.",
    FailureReason.MODEL_REFUSED: "The model provider declined the request, even after"
    " the configured fallback.",
}


def classify(reason: FailureReason) -> FailureClass:
    match reason:
        case (
            FailureReason.UNSUPPORTED_FORMAT
            | FailureReason.XLS_IS_HTML
            | FailureReason.PASSWORD_PROTECTED
            | FailureReason.CORRUPT_FILE
            | FailureReason.EMPTY_DOCUMENT
            | FailureReason.NO_TEXT_AFTER_OCR
            | FailureReason.DOCUMENT_TOO_LARGE
            | FailureReason.MODEL_REFUSED
        ):
            return FailureClass.PERMANENT
        case (
            FailureReason.MODEL_UNAVAILABLE
            | FailureReason.MODEL_RATE_LIMITED
            | FailureReason.MODEL_OUTPUT_INVALID
            | FailureReason.ORIGINAL_DOWNLOAD_FAILED
            | FailureReason.EXTRACTOR_RESOURCE_EXHAUSTED
            | FailureReason.EXTRACTOR_INTERNAL_ERROR
        ):
            return FailureClass.TECHNICAL
        case (
            FailureReason.ORIGINAL_NOT_FOUND | FailureReason.ORIGINAL_CHECKSUM_MISMATCH
        ):
            return FailureClass.ORIGINAL


def permanent_detail(reason: FailureReason) -> str:
    """What the owner can do about a permanent failure."""
    return _PERMANENT_DETAILS[reason]


def exhausted_detail(last_code: str) -> str:
    """The claim's function writes the same sentence for ``LEASE_EXPIRED``."""
    return (
        "Extraction kept failing with technical errors, the last one"
        f" {last_code}. Upload the file again later."
    )


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """In whole seconds, so no backoff overflows however many failures it follows."""

    max_technical_failures: int
    base_seconds: int
    max_seconds: int

    def exhausted(self, failures: int) -> bool:
        return failures >= self.max_technical_failures

    def backoff(self, failures: int) -> timedelta:
        """The wait after the ``failures``-th consecutive technical failure."""
        return timedelta(
            seconds=min(self.base_seconds * 2 ** (failures - 1), self.max_seconds)
        )

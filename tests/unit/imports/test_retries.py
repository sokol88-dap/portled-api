"""How a reported failure is handled, and when its job is tried again
(docs/import-pipeline.md#jobs-leases-and-retries)."""

from datetime import timedelta

import pytest

from src.imports.core.retries import (
    FailureClass,
    FailureReason,
    RetryPolicy,
    classify,
    exhausted_detail,
    permanent_detail,
)

PERMANENT = FailureClass.PERMANENT
TECHNICAL = FailureClass.TECHNICAL
ORIGINAL = FailureClass.ORIGINAL
# The contract's FailureReason table, written out so a change to either fails here.
CLASSES = {
    "unsupported_format": PERMANENT,
    "xls_is_html": PERMANENT,
    "password_protected": PERMANENT,
    "corrupt_file": PERMANENT,
    "empty_document": PERMANENT,
    "no_text_after_ocr": PERMANENT,
    "document_too_large": PERMANENT,
    "model_refused": PERMANENT,
    "model_unavailable": TECHNICAL,
    "model_rate_limited": TECHNICAL,
    "model_output_invalid": TECHNICAL,
    "original_download_failed": TECHNICAL,
    "extractor_resource_exhausted": TECHNICAL,
    "extractor_internal_error": TECHNICAL,
    "original_not_found": ORIGINAL,
    "original_checksum_mismatch": ORIGINAL,
}
DEFAULTS = RetryPolicy(max_technical_failures=5, base_seconds=30, max_seconds=3600)


def test_every_reason_has_a_class() -> None:
    assert {reason.value for reason in FailureReason} == set(CLASSES)


@pytest.mark.parametrize(("reason", "expected"), CLASSES.items(), ids=CLASSES.keys())
def test_each_reason_is_classified_as_the_contract_says(
    reason: str, expected: FailureClass
) -> None:
    assert classify(FailureReason(reason)) is expected


PERMANENT_REASONS = [reason for reason, kind in CLASSES.items() if kind is PERMANENT]


@pytest.mark.parametrize("reason", PERMANENT_REASONS)
def test_a_permanent_reason_tells_the_owner_what_to_do(reason: str) -> None:
    assert permanent_detail(FailureReason(reason)).endswith(".")


@pytest.mark.parametrize(
    ("failures", "seconds"),
    [(1, 30), (2, 60), (3, 120), (7, 1920), (8, 3600), (9, 3600), (1000, 3600)],
)
def test_the_backoff_doubles_from_the_base_up_to_the_maximum(
    failures: int, seconds: int
) -> None:
    assert DEFAULTS.backoff(failures) == timedelta(seconds=seconds)


def test_a_base_above_the_maximum_waits_the_maximum() -> None:
    policy = RetryPolicy(max_technical_failures=5, base_seconds=600, max_seconds=60)

    assert policy.backoff(1) == timedelta(seconds=60)


@pytest.mark.parametrize(("failures", "exhausted"), [(1, False), (4, False), (5, True)])
def test_a_job_has_run_out_of_retries_at_the_limit(
    failures: int, exhausted: bool
) -> None:
    assert DEFAULTS.exhausted(failures) is exhausted


def test_the_detail_of_exhausted_retries_names_the_last_code() -> None:
    assert "model_rate_limited" in exhausted_detail("model_rate_limited")

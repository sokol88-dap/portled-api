"""The stage an owner sees, and the phases a lease moves a job through
(docs/import-pipeline.md#stages)."""

from datetime import UTC, datetime, timedelta

import pytest

from src.imports.core.stages import ImportStage, advanced, public_stage

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
LIVE = NOW + timedelta(seconds=1)
LEASED = [ImportStage.READING, ImportStage.EXTRACTING, ImportStage.CHECKING]
UNLEASED = [
    ImportStage.QUEUED,
    ImportStage.REVIEW,
    ImportStage.COMMITTED,
    ImportStage.FAILED,
]


@pytest.mark.parametrize("stage", [*LEASED, *UNLEASED])
def test_a_job_under_a_live_lease_shows_its_stage(stage: ImportStage) -> None:
    assert public_stage(stage, LIVE, NOW, extracted=False) is stage


@pytest.mark.parametrize("stage", LEASED)
@pytest.mark.parametrize(
    "lease_expires_at", [None, NOW, NOW - timedelta(days=180)], ids=str
)
def test_a_job_no_extractor_holds_shows_queued(
    stage: ImportStage, lease_expires_at: datetime | None
) -> None:
    """A lease that expires now has expired: the API accepts one only before."""
    assert (
        public_stage(stage, lease_expires_at, NOW, extracted=False)
        is ImportStage.QUEUED
    )


@pytest.mark.parametrize("stage", UNLEASED)
def test_a_job_outside_extraction_shows_its_stage_without_a_lease(
    stage: ImportStage,
) -> None:
    assert public_stage(stage, None, NOW, extracted=False) is stage


def test_a_job_whose_attempt_completed_shows_checking_without_a_lease() -> None:
    """It waits for the API's checks, not for an extractor."""
    assert public_stage(ImportStage.CHECKING, None, NOW, extracted=True) is (
        ImportStage.CHECKING
    )


@pytest.mark.parametrize(
    ("stage", "phase", "expected"),
    [
        (ImportStage.READING, ImportStage.EXTRACTING, ImportStage.EXTRACTING),
        (ImportStage.READING, ImportStage.CHECKING, ImportStage.CHECKING),
        (ImportStage.EXTRACTING, ImportStage.CHECKING, ImportStage.CHECKING),
        (ImportStage.EXTRACTING, ImportStage.EXTRACTING, ImportStage.EXTRACTING),
        (ImportStage.CHECKING, ImportStage.READING, ImportStage.CHECKING),
        (ImportStage.EXTRACTING, ImportStage.READING, ImportStage.EXTRACTING),
    ],
    ids=["forward", "skip", "last", "same", "never-back", "never-back-one"],
)
def test_a_phase_moves_a_job_forward_only(
    stage: ImportStage, phase: ImportStage, expected: ImportStage
) -> None:
    assert advanced(stage, phase) is expected

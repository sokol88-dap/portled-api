"""An import's stages, and the one its owner sees (docs/import-pipeline.md#stages)."""

from datetime import datetime
from enum import StrEnum


class ImportStage(StrEnum):
    QUEUED = "queued"
    READING = "reading"
    EXTRACTING = "extracting"
    CHECKING = "checking"
    REVIEW = "review"
    COMMITTED = "committed"
    FAILED = "failed"


# The stages an extractor works in, in the order its phases go through them.
LEASED_STAGES = (ImportStage.READING, ImportStage.EXTRACTING, ImportStage.CHECKING)
# The stages of a job whose extraction hasn't finished.
OPEN_STAGES = (ImportStage.QUEUED, *LEASED_STAGES)


def public_stage(
    stage: ImportStage, lease_expires_at: datetime | None, now: datetime
) -> ImportStage:
    """``queued`` for a job that no extractor holds, whatever stage its last lease
    reached: that lease expired or ended, and the job waits for a claim."""
    if stage in LEASED_STAGES and (lease_expires_at is None or lease_expires_at <= now):
        return ImportStage.QUEUED
    return stage


def advanced(stage: ImportStage, phase: ImportStage) -> ImportStage:
    """The later of the two: a heartbeat's phase never moves a job back."""
    return max(stage, phase, key=LEASED_STAGES.index)

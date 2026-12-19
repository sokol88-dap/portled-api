"""Which attempt a claim resumes (docs/import-pipeline.md#extraction-results-and-
checkpoints): only one whose results came from the same versions, so fragments,
refs and items of different versions never mix."""

from dataclasses import asdict, dataclass

from src.common.fingerprints import fingerprint


@dataclass(frozen=True, slots=True)
class ExtractorVersions:
    """What produced an attempt's results. Where inference ran is part of it: a
    resumed attempt must keep the consent checks of its holder."""

    extractor_version: str
    reader_version: str
    chunking_version: str
    schema_version: str
    instruction_version: str
    model_identifier: str
    inference_location: str


def checkpoint_key(versions: ExtractorVersions) -> bytes:
    """The SHA-256 of the versions: equal only for the same versions."""
    return fingerprint(asdict(versions))

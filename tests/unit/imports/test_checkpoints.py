"""A request's digest, by which a repeated chunk is known, and the checkpoint key,
by which a claim knows the attempt it may resume
(docs/import-pipeline.md#extraction-results-and-checkpoints)."""

import dataclasses
import json

import pytest

from src.common.fingerprints import fingerprint
from src.imports.core.checkpoints import ExtractorVersions, checkpoint_key

VERSIONS = ExtractorVersions(
    extractor_version="1.0.0",
    reader_version="1",
    chunking_version="1",
    schema_version="1",
    instruction_version="1",
    model_identifier="controlled",
    inference_location="local",
)


def digest_of(sent: str) -> bytes:
    """As the API takes it: of the body as parsed from what was sent."""
    return fingerprint(json.loads(sent))


def test_the_digest_ignores_key_order_and_whitespace() -> None:
    assert digest_of('{"chunk_no": 1, "locator": "rows:1-7"}') == digest_of(
        '{\n  "locator":"rows:1-7",\n  "chunk_no":1\n}'
    )


@pytest.mark.parametrize(
    "other",
    [
        '{"chunk_no": 1, "locator": "rows:1-8"}',
        '{"chunk_no": 1, "locator": "rows:1-7", "title": null}',
        '{"chunk_no": 1, "locator": "Rows:1-7"}',
    ],
    ids=["another-value", "a-null-for-a-missing-field", "another-case"],
)
def test_another_body_has_another_digest(other: str) -> None:
    assert digest_of('{"chunk_no": 1, "locator": "rows:1-7"}') != digest_of(other)


def test_the_same_versions_have_the_same_key() -> None:
    assert checkpoint_key(VERSIONS) == checkpoint_key(dataclasses.replace(VERSIONS))
    assert len(checkpoint_key(VERSIONS)) == 32


@pytest.mark.parametrize(
    "field", [field.name for field in dataclasses.fields(ExtractorVersions)]
)
def test_any_other_version_changes_the_key(field: str) -> None:
    other = dataclasses.replace(VERSIONS, **{field: "other"})

    assert checkpoint_key(other) != checkpoint_key(VERSIONS)

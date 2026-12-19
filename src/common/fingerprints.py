"""The SHA-256 of a request body, by which a repeated request is known: an
idempotency key's (docs/accounting.md#idempotency) and the internal job API's
(docs/import-pipeline.md#jobs-leases-and-retries)."""

import hashlib
import json
from collections.abc import Mapping


def fingerprint(body: Mapping[str, object]) -> bytes:
    """The SHA-256 of ``body`` as canonical JSON: sorted keys, no whitespace, UTF-8,
    strings unchanged."""
    canonical = json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode()).digest()

"""JSON log lines that never carry secrets or document content."""

import json
import logging
import sys
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

REDACTED = "[redacted]"

# Whole, case-insensitive keys: substrings would hide fields like input_tokens.
SENSITIVE_KEYS = frozenset(
    {
        "authorization",
        "cookie",
        "set-cookie",
        "x-csrf-token",
        "password",
        "token",
        "secret",
        "_csrf",
        "api_key",
        "access_token",
        "refresh_token",
        "id_token",
        "client_secret",
        "lease-token",
        "lease_token",
        # A presigned URL reads an original until it expires.
        "url",
    }
)

REQUEST_ID: ContextVar[str | None] = ContextVar("request_id", default=None)

_STANDARD_RECORD_ATTRIBUTES = frozenset(vars(logging.makeLogRecord({}))) | {
    "message",
    "asctime",
}


@dataclass(frozen=True, slots=True, repr=False)
class DocumentContent:
    """Owner document text, redacted wherever it ends up in a log line."""

    text: str

    def __repr__(self) -> str:
        return REDACTED


def redact(value: object) -> object:
    if isinstance(value, DocumentContent):
        return REDACTED
    # isinstance leaves the element types unknown; redaction needs only objects.
    if isinstance(value, Mapping):
        fields = cast(Mapping[object, object], value)
        return {
            key: REDACTED if _is_sensitive(key) else redact(item)
            for key, item in fields.items()
        }
    if isinstance(value, list | tuple):
        items = cast(Sequence[object], value)
        return [redact(item) for item in items]
    return value


def _is_sensitive(key: object) -> bool:
    return isinstance(key, str) and key.casefold() in SENSITIVE_KEYS


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        fields: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "event": record.getMessage(),
        }
        if (request_id := REQUEST_ID.get()) is not None:
            fields["request_id"] = request_id
        fields.update(_extra_fields(record))
        return json.dumps(redact(fields), default=str)


def _extra_fields(record: logging.LogRecord) -> dict[str, object]:
    return {
        key: value
        for key, value in vars(record).items()
        if key not in _STANDARD_RECORD_ATTRIBUTES
    }


# Below WARNING they write signatures and signed requests into the message text,
# where no field name can redact them: a presigned URL could be rebuilt from it.
QUIET_LIBRARIES = ("botocore",)


def log_as_json() -> None:
    """Log JSON to stdout from INFO up, unless the root logger is already set up.
    Either way, the libraries that log credentials log only from WARNING up."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    for library in QUIET_LIBRARIES:
        logging.getLogger(library).setLevel(logging.WARNING)

"""JSON log lines that never carry secrets or document content.

The rules are in docs/security.md#logging-and-secrets, and the field names in
docs/operations.md#observability.
"""

import json
import logging
import sys
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

REDACTED = "[redacted]"

# Matched whole and without regard to case. A substring match would also hide
# harmless fields such as the model's ``usage.input_tokens``.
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
    }
)

# The ID of the request being served. The request-ID middleware (step 0.5) sets
# it, so every line logged while serving a request carries it.
REQUEST_ID: ContextVar[str | None] = ContextVar("request_id", default=None)

# What every record has. Anything else on a record came in through ``extra=``.
_STANDARD_RECORD_ATTRIBUTES = frozenset(vars(logging.makeLogRecord({}))) | {
    "message",
    "asctime",
}


@dataclass(frozen=True, slots=True, repr=False)
class DocumentContent:
    """Text from an owner's document, marked so that a log never shows it.

    The marker holds wherever the value ends up: as a field, nested in one, or
    formatted into the message.
    """

    text: str

    def __repr__(self) -> str:
        return REDACTED


def redact(value: object) -> object:
    """Replace sensitive fields and document content with ``[redacted]``.

    Walks nested mappings, lists and tuples. Other values are returned unchanged.
    """
    if isinstance(value, DocumentContent):
        return REDACTED
    # isinstance can't check type arguments, so it leaves the element types
    # unknown. The casts say what redaction needs: any object, examined at runtime.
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
    """Write a record as one JSON line, after redaction."""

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
        # UUIDs, Decimals and dates are written as their string form.
        return json.dumps(redact(fields), default=str)


def _extra_fields(record: logging.LogRecord) -> dict[str, object]:
    return {
        key: value
        for key, value in vars(record).items()
        if key not in _STANDARD_RECORD_ATTRIBUTES
    }


def log_as_json() -> None:
    """Send the process's log lines to stdout as JSON, from INFO up.

    It configures the root logger only if nothing has yet, as under uvicorn,
    whose own loggers don't reach it, and Alembic. A test run's capture stays.
    """
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])

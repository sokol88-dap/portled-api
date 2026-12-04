"""JSON log lines: redaction (docs/security.md#logging-and-secrets) and the field
names in docs/operations.md#observability."""

import io
import json
import logging
import subprocess
import sys
from collections.abc import Mapping
from datetime import datetime, timedelta
from uuid import UUID

import pytest

from src.logging import REQUEST_ID, DocumentContent, JsonFormatter

REDACTED = "[redacted]"
STATEMENT_LINE = "31.10.2026 | Interest credited | 20.00 | GEL"


def write_log(
    event: str, *args: object, extra: Mapping[str, object] | None = None
) -> str:
    """Log one INFO record through the JSON formatter and return the line written."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("tests.logging_redaction")
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        logger.info(event, *args, extra=extra)
    finally:
        logger.removeHandler(handler)

    return stream.getvalue()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param(
            "Authorization", "Bearer eyJnot-a-real-access-token", id="authorization"
        ),
        pytest.param("Cookie", "portled_session=not-a-real-session", id="cookie"),
        pytest.param(
            "Set-Cookie",
            "__Host-portled_session=not-a-real-session; HttpOnly",
            id="set-cookie",
        ),
        pytest.param("password", "not-a-real-password", id="password"),
        pytest.param("token", "not-a-real-token", id="token"),
        pytest.param("secret", "not-a-real-secret", id="secret"),
        pytest.param("_csrf", "not-a-real-csrf-token", id="csrf-form-field"),
        pytest.param("X-CSRF-Token", "not-a-real-csrf-token", id="csrf-header"),
        pytest.param("api_key", "not-a-real-api-key", id="api-key"),
        pytest.param("access_token", "eyJnot-a-real-token", id="access-token"),
        pytest.param("refresh_token", "eyJnot-a-real-token", id="refresh-token"),
        pytest.param("id_token", "eyJnot-a-real-token", id="id-token"),
        pytest.param("client_secret", "not-a-real-secret", id="client-secret"),
    ],
)
def test_sensitive_field_is_redacted(field: str, value: str) -> None:
    line = write_log("request.received", extra={field: value})

    assert json.loads(line)[field] == REDACTED
    assert value not in line


def test_document_content_is_redacted() -> None:
    line = write_log(
        "fragment.read", extra={"fragment": DocumentContent(STATEMENT_LINE)}
    )

    assert json.loads(line)["fragment"] == REDACTED
    assert STATEMENT_LINE not in line


def test_document_content_in_the_message_is_redacted() -> None:
    line = write_log("fragment.read %s", DocumentContent(STATEMENT_LINE))

    assert json.loads(line)["event"] == f"fragment.read {REDACTED}"
    assert STATEMENT_LINE not in line


def test_nested_values_are_redacted() -> None:
    line = write_log(
        "request.received",
        extra={
            "request": {
                "headers": {
                    "Cookie": "portled_session=nested",
                    "Accept": "text/html",
                },
                "fields": ({"login": "alice", "password": "nested-password"},),
                "fragments": [DocumentContent(STATEMENT_LINE)],
            }
        },
    )

    assert json.loads(line)["request"] == {
        "headers": {"Cookie": REDACTED, "Accept": "text/html"},
        "fields": [{"login": "alice", "password": REDACTED}],
        "fragments": [REDACTED],
    }


def test_field_names_match_without_regard_to_case() -> None:
    line = write_log(
        "request.received",
        extra={
            "AUTHORIZATION": "Bearer upper-case-token",
            "Password": "mixed-case",
        },
    )

    fields = json.loads(line)
    assert fields["AUTHORIZATION"] == REDACTED
    assert fields["Password"] == REDACTED


def test_other_fields_are_written_unchanged() -> None:
    owner_id = UUID("019ad5a4-2b1c-7e3f-9a0b-1c2d3e4f5a6b")

    line = write_log(
        "model.called",
        extra={
            "owner_id": owner_id,
            "stage": "extraction",
            "usage": {"input_tokens": 1200, "output_tokens": 300},
        },
    )

    fields = json.loads(line)
    assert fields["owner_id"] == str(owner_id)
    assert fields["stage"] == "extraction"
    assert fields["usage"] == {"input_tokens": 1200, "output_tokens": 300}


def test_record_uses_the_observability_field_names() -> None:
    line = write_log(
        "request.finished",
        extra={
            "route": "/api/v1/accounts/{account_id}",
            "status": 200,
            "duration_ms": 12,
        },
    )

    fields = json.loads(line)
    assert list(fields) == [
        "ts",
        "level",
        "event",
        "route",
        "status",
        "duration_ms",
    ]
    assert datetime.fromisoformat(fields["ts"]).utcoffset() == timedelta(0)
    assert fields["level"] == "INFO"
    assert fields["event"] == "request.finished"


def test_request_id_of_the_current_request_is_written() -> None:
    request_id = "019ad5a4-2b1c-7e3f-9a0b-000000000001"
    reset_token = REQUEST_ID.set(request_id)
    try:
        line = write_log("request.received")
    finally:
        REQUEST_ID.reset(reset_token)

    assert json.loads(line)["request_id"] == request_id


def test_a_process_logs_its_events_to_stdout_as_redacted_json() -> None:
    """As uvicorn runs the API: a new process, whose root logger nothing has
    configured yet (docs/operations.md#observability)."""
    script = (
        "import logging; from src.logging import log_as_json; log_as_json();"
        " logging.getLogger('src.auth.dependencies').info('auth.token_rejected',"
        " extra={'reason': 'expired', 'authorization': 'Bearer eyJnot-a-token'})"
    )

    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )

    [line] = result.stdout.splitlines()
    fields = json.loads(line)
    assert (fields["level"], fields["event"], fields["reason"]) == (
        "INFO",
        "auth.token_rejected",
        "expired",
    )
    assert fields["authorization"] == REDACTED
    assert "eyJnot-a-token" not in result.stdout + result.stderr

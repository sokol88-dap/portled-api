"""The OpenAPI document: the security schemes, and the security each endpoint
declares (docs/api.md#openapi)."""

from typing import TYPE_CHECKING, Any

from src.config import ApiSettings

if TYPE_CHECKING:
    from conftest import Browser, OpenBrowser

# Each object is one way to authenticate. The schemes in one object are all needed.
type Requirements = list[dict[str, list[str]]]
SESSION_ONLY_READ: Requirements = [{"sessionCookie": []}]
SESSION_ONLY_WRITE: Requirements = [{"sessionCookie": [], "csrfToken": []}]
SESSION_OR_TOKEN_READ: Requirements = [{"sessionCookie": []}, {"bearerToken": []}]
SESSION_ONLY = {
    "POST /api/v1/auth/logout",
    "GET /api/v1/auth/tokens",
    "POST /api/v1/auth/tokens",
    "DELETE /api/v1/auth/tokens/{token_id}",
}


def api_operations(browser: Browser) -> dict[str, dict[str, Any]]:
    """Each operation under ``/api/v1`` by method and path, such as
    ``GET /api/v1/auth/me``."""
    schema = browser.client.get("/openapi.json").json()
    return {
        f"{method.upper()} {path}": operation
        for path, item in schema["paths"].items()
        if path.startswith("/api/v1/")
        for method, operation in item.items()
    }


def test_the_three_security_schemes_are_published(browser: Browser) -> None:
    schema = browser.client.get("/openapi.json").json()

    assert schema["components"]["securitySchemes"] == {
        "sessionCookie": {
            "type": "apiKey",
            "in": "cookie",
            "name": "__Host-portled_session",
        },
        "csrfToken": {"type": "apiKey", "in": "header", "name": "X-CSRF-Token"},
        "bearerToken": {"type": "http", "scheme": "bearer"},
    }


def test_local_http_mode_publishes_its_own_cookie_name(
    open_browser: OpenBrowser, local_api_settings: ApiSettings
) -> None:
    schema = open_browser(local_api_settings).client.get("/openapi.json").json()

    assert schema["components"]["securitySchemes"]["sessionCookie"]["name"] == (
        "portled_session"
    )


def test_every_api_operation_declares_its_security(browser: Browser) -> None:
    security = {
        operation: details.get("security")
        for operation, details in api_operations(browser).items()
    }

    assert security == {
        "POST /api/v1/auth/login": [],
        "GET /api/v1/auth/me": SESSION_OR_TOKEN_READ,
        "POST /api/v1/auth/logout": SESSION_ONLY_WRITE,
        "GET /api/v1/auth/tokens": SESSION_ONLY_READ,
        "POST /api/v1/auth/tokens": SESSION_ONLY_WRITE,
        "DELETE /api/v1/auth/tokens/{token_id}": SESSION_ONLY_WRITE,
    }


def test_session_only_operations_are_marked(browser: Browser) -> None:
    marked = {
        operation
        for operation, details in api_operations(browser).items()
        if details.get("x-session-only") is True
    }

    assert marked == SESSION_ONLY


def test_session_only_operations_document_403_with_the_error_envelope(
    browser: Browser,
) -> None:
    operations = api_operations(browser)

    forbidden = {
        operation: operations[operation]["responses"]["403"]["content"][
            "application/json"
        ]["schema"]
        for operation in SESSION_ONLY
    }

    envelope = {"$ref": "#/components/schemas/ErrorEnvelope"}
    assert forbidden == {operation: envelope for operation in SESSION_ONLY}


# The error statuses each operation documents. FastAPI adds a 422 wherever a
# route takes parameters. 413 is listed where a body is read.
ERROR_STATUSES = {
    "POST /api/v1/auth/login": ["401", "403", "413", "422", "429"],
    "GET /api/v1/auth/me": ["401", "422"],
    "POST /api/v1/auth/logout": ["401", "403", "413", "422"],
    "GET /api/v1/auth/tokens": ["401", "403", "422"],
    "POST /api/v1/auth/tokens": ["401", "403", "413", "422"],
    "DELETE /api/v1/auth/tokens/{token_id}": ["401", "403", "404", "422"],
}
ERROR_ENVELOPE = {"$ref": "#/components/schemas/ErrorEnvelope"}


def test_every_api_operation_documents_its_errors_with_the_error_envelope(
    browser: Browser,
) -> None:
    errors = {
        operation: {
            status: response["content"]["application/json"]["schema"]
            for status, response in details["responses"].items()
            if int(status) >= 400
        }
        for operation, details in api_operations(browser).items()
    }

    assert errors == {
        operation: dict.fromkeys(statuses, ERROR_ENVELOPE)
        for operation, statuses in ERROR_STATUSES.items()
    }


def test_fastapis_own_validation_error_schema_is_not_published(
    browser: Browser,
) -> None:
    schemas = browser.client.get("/openapi.json").json()["components"]["schemas"]

    assert "HTTPValidationError" not in schemas
    assert "ValidationError" not in schemas


def test_token_issuance_publishes_its_json_request_body(browser: Browser) -> None:
    operation = api_operations(browser)["POST /api/v1/auth/tokens"]

    body = operation["requestBody"]["content"]["application/json"]["schema"]

    assert operation["requestBody"]["required"] is True
    assert set(body["properties"]) == {"name", "expires_at"}
    assert body["required"] == ["name"]
    assert body["additionalProperties"] is False

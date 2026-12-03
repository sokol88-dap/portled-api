"""The security and the errors of the OpenAPI document (docs/api.md#openapi).

FastAPI's own security classes would list every scheme of an endpoint as an
alternative. A session write needs the cookie and the CSRF token together, so
each route states its requirement with these values instead. Each route also
names the errors it answers with, which all share the error envelope.
"""

from http import HTTPStatus

from fastapi import FastAPI

from src.api.errors import ErrorEnvelope

# Each value is a route's openapi_extra. In a requirement list, each object is
# one way to authenticate, and the schemes inside one object are all needed.
NO_CREDENTIALS: dict[str, object] = {"security": []}
SESSION_OR_TOKEN_READ: dict[str, object] = {
    "security": [{"sessionCookie": []}, {"bearerToken": []}]
}
SESSION_ONLY_READ: dict[str, object] = {
    "security": [{"sessionCookie": []}],
    "x-session-only": True,
}
SESSION_ONLY_WRITE: dict[str, object] = {
    "security": [{"sessionCookie": [], "csrfToken": []}],
    "x-session-only": True,
}

# What each error status means. The reasons are listed in docs/api.md#reason-codes.
_ERROR_DESCRIPTIONS = {
    HTTPStatus.UNAUTHORIZED: (
        "The credentials are missing or invalid: not_authenticated,"
        " invalid_session, invalid_token or invalid_credentials."
    ),
    HTTPStatus.FORBIDDEN: (
        "csrf_invalid: a cookie write without the right CSRF token."
        " session_required: a Bearer token on a session-only endpoint."
    ),
    HTTPStatus.NOT_FOUND: "not_found: missing, or another owner's.",
    HTTPStatus.CONTENT_TOO_LARGE: "content_too_large: the body is too large.",
    HTTPStatus.UNPROCESSABLE_CONTENT: (
        "validation_error: fields lists each invalid field and its reason."
    ),
    HTTPStatus.TOO_MANY_REQUESTS: (
        "rate_limited: too many failed sign-ins. Retry-After says when to retry."
    ),
}
_ERROR_ENVELOPE_REF = {"$ref": f"#/components/schemas/{ErrorEnvelope.__name__}"}


def error_responses(*statuses: HTTPStatus) -> dict[int | str, dict[str, object]]:
    """A route's ``responses``: the errors it answers with, besides the 422 that
    FastAPI lists for any route that takes parameters."""
    return {
        status.value: {
            "model": ErrorEnvelope,
            "description": _ERROR_DESCRIPTIONS[status],
        }
        for status in statuses
    }


def publish_security_schemes(app: FastAPI, session_cookie: str) -> None:
    """Add the schemes to ``app``'s OpenAPI document, which FastAPI builds once
    and keeps. ``session_cookie`` is the session cookie's name, which differs in
    local HTTP mode."""
    components = app.openapi().setdefault("components", {})
    components["securitySchemes"] = {
        "sessionCookie": {"type": "apiKey", "in": "cookie", "name": session_cookie},
        "csrfToken": {"type": "apiKey", "in": "header", "name": "X-CSRF-Token"},
        "bearerToken": {"type": "http", "scheme": "bearer"},
    }


def publish_validation_errors_as_envelopes(app: FastAPI) -> None:
    """Point every 422 at the error envelope.

    FastAPI documents its 422 with a schema of its own, but every validation
    error is answered with the envelope (``errors.invalid_request``), so its
    schema is removed.
    """
    schema = app.openapi()
    unprocessable = str(HTTPStatus.UNPROCESSABLE_CONTENT.value)
    for path in schema["paths"].values():
        for operation in path.values():
            responses = operation.get("responses", {})
            if unprocessable in responses:
                responses[unprocessable] = {
                    "description": _ERROR_DESCRIPTIONS[
                        HTTPStatus.UNPROCESSABLE_CONTENT
                    ],
                    "content": {"application/json": {"schema": _ERROR_ENVELOPE_REF}},
                }
    for fastapi_schema in ("HTTPValidationError", "ValidationError"):
        schema["components"]["schemas"].pop(fastapi_schema, None)

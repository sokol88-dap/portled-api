"""The security and the errors of the OpenAPI document (docs/api.md#openapi).

Each route states its security requirement with these values, and names the
errors it answers with, which all share the error envelope.
"""

from http import HTTPStatus

from fastapi import FastAPI

from src.api.errors import ErrorEnvelope

# A route's openapi_extra. Each object in a requirement list is one way to
# authenticate: signing in through the identity provider, or a Bearer token
# obtained some other way. Both send the same access token.
ACCESS_TOKEN: dict[str, object] = {"security": [{"oidc": []}, {"bearerToken": []}]}

# What each error status means. The reasons are listed in docs/api.md#reason-codes.
_ERROR_DESCRIPTIONS = {
    HTTPStatus.UNAUTHORIZED: (
        "The access token is missing or invalid: not_authenticated or invalid_token."
    ),
    HTTPStatus.FORBIDDEN: (
        "access_denied: the identity may not use Portled. It lacks the role"
        " Portled requires, or its token wasn't issued to a client that acts for"
        " a person. account_disabled: the local account is disabled."
    ),
    HTTPStatus.NOT_FOUND: (
        "not_found: the record, or one the request refers to, is missing or"
        " belongs to another owner."
    ),
    HTTPStatus.CONFLICT: (
        "asset_identifier_exists: an identifier sent is already another asset's."
        " asset_id names that asset."
    ),
    HTTPStatus.UNPROCESSABLE_CONTENT: (
        "validation_error: fields lists each invalid field and its reason."
    ),
    HTTPStatus.SERVICE_UNAVAILABLE: (
        "identity_provider_unavailable: the access token can't be checked now."
        " Retry-After says when to retry."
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


def publish_security_schemes(app: FastAPI, issuer: str) -> None:
    """Add the schemes to ``app``'s OpenAPI document, which FastAPI builds once
    and keeps. ``oidc`` points at the discovery document of ``issuer``, from which
    Swagger UI learns where to sign in."""
    components = app.openapi().setdefault("components", {})
    components["securitySchemes"] = {
        "oidc": {
            "type": "openIdConnect",
            "openIdConnectUrl": f"{issuer.rstrip('/')}/.well-known/openid-configuration",
        },
        "bearerToken": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"},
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

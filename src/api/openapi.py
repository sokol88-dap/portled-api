"""The security schemes and error responses of the OpenAPI document."""

from http import HTTPStatus

from fastapi import FastAPI

from src.api.errors import ErrorEnvelope

ACCESS_TOKEN: dict[str, object] = {"security": [{"oidc": []}, {"bearerToken": []}]}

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
    return {
        status.value: {
            "model": ErrorEnvelope,
            "description": _ERROR_DESCRIPTIONS[status],
        }
        for status in statuses
    }


def publish_security_schemes(app: FastAPI, issuer: str) -> None:
    """Edit the cached schema: FastAPI builds ``app.openapi()`` once and keeps it."""
    components = app.openapi().setdefault("components", {})
    components["securitySchemes"] = {
        "oidc": {
            "type": "openIdConnect",
            "openIdConnectUrl": f"{issuer.rstrip('/')}/.well-known/openid-configuration",
        },
        "bearerToken": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"},
    }


def publish_validation_errors_as_envelopes(app: FastAPI) -> None:
    """Point every 422 at the error envelope, which answers every validation error."""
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

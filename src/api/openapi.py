"""The version, security schemes and error responses of the OpenAPI document."""

from http import HTTPStatus

from fastapi import FastAPI

from src.api.errors import ErrorEnvelope
from src.common.errors import (
    ASSET_IDENTIFIER_EXISTS,
    CANDIDATE_ALREADY_LINKED,
    IDEMPOTENCY_KEY_REUSED,
    IMPORT_ALREADY_COMMITTED,
    IMPORT_NOT_IN_REVIEW,
    INSUFFICIENT_QUANTITY,
    LOT_ALLOCATION_CONFLICT,
    LOT_NOT_AVAILABLE,
    OPENING_EXISTS,
    ORIGINAL_UNAVAILABLE,
    STALE_REVISION,
    UNRESOLVED_ITEMS,
)

# The version of the public API's contract, docs/contracts/portled-api-v1.json, and
# not of the package (docs/api.md#openapi says when to raise it).
PUBLIC_CONTRACT_VERSION = "1.0.0"

ACCESS_TOKEN: dict[str, object] = {"security": [{"oidc": []}, {"bearerToken": []}]}

_ERROR_DESCRIPTIONS = {
    HTTPStatus.BAD_REQUEST: (
        "bad_request: the multipart body is malformed, ends early or has no boundary."
    ),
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
    HTTPStatus.CONTENT_TOO_LARGE: (
        "file_too_large: the file is larger than this API accepts."
    ),
    HTTPStatus.UNPROCESSABLE_CONTENT: (
        "validation_error: fields lists each invalid field and its reason."
    ),
    HTTPStatus.SERVICE_UNAVAILABLE: (
        "identity_provider_unavailable: the access token can't be checked now."
        " Retry-After says when to retry."
    ),
}
# A 409 lists only the reasons its own route gives (conflict_responses).
_CONFLICT_DESCRIPTIONS = {
    ASSET_IDENTIFIER_EXISTS: (
        "asset_identifier_exists: an identifier sent is already another asset's."
        " asset_id names that asset."
    ),
    IDEMPOTENCY_KEY_REUSED: (
        "idempotency_key_reused: the Idempotency-Key was sent before with another body."
    ),
    INSUFFICIENT_QUANTITY: (
        "insufficient_quantity: the change would leave a balance below zero at the"
        " end of a day. shortfall names the holder, asset, bucket, day and missing"
        " quantity."
    ),
    LOT_NOT_AVAILABLE: (
        "lot_not_available: a lot allocation would draw more than the lot's portion"
        " at that holder."
    ),
    LOT_ALLOCATION_CONFLICT: (
        "lot_allocation_conflict: the change would break the lot allocations of"
        " later operations. operation_ids lists them."
    ),
    OPENING_EXISTS: (
        "opening_exists: the account already has an opening for this asset, and"
        " adopt_as_opening wasn't sent."
    ),
    STALE_REVISION: (
        "stale_revision: expected_revision isn't the current revision of the"
        " operation or the import. current_revision names it."
    ),
    ORIGINAL_UNAVAILABLE: (
        "original_unavailable: the stored original is missing or damaged. Upload"
        " the same file again, or ask the operator to restore it."
    ),
    IMPORT_NOT_IN_REVIEW: (
        "import_not_in_review: the import is still being extracted, or was"
        " committed, or failed."
    ),
    IMPORT_ALREADY_COMMITTED: (
        "import_already_committed: the import was committed before, whatever the"
        " Idempotency-Key. Nothing is posted again."
    ),
    UNRESOLVED_ITEMS: (
        "unresolved_items: item_ids lists the items that need the owner's decision,"
        " or whose proposal changed because the owner's records did."
    ),
    CANDIDATE_ALREADY_LINKED: (
        "candidate_already_linked: another item, or joined pair, of the import is"
        " linked to the same record."
    ),
}
_OBJECT_STORE_UNAVAILABLE = (
    "object_store_unavailable: the object store can't be reached now. Nothing else"
    " depends on it."
)
_ERROR_ENVELOPE_REF = {"$ref": f"#/components/schemas/{ErrorEnvelope.__name__}"}


def error_responses(*statuses: HTTPStatus) -> dict[int | str, dict[str, object]]:
    return {
        status.value: {
            "model": ErrorEnvelope,
            "description": _ERROR_DESCRIPTIONS[status],
        }
        for status in statuses
    }


def object_store_responses() -> dict[int | str, dict[str, object]]:
    """The 503 of a route that reaches the object store, which has two reasons."""
    status = HTTPStatus.SERVICE_UNAVAILABLE
    return {
        status.value: {
            "model": ErrorEnvelope,
            "description": f"{_ERROR_DESCRIPTIONS[status]} {_OBJECT_STORE_UNAVAILABLE}",
        }
    }


def conflict_responses(*reasons: str) -> dict[int | str, dict[str, object]]:
    """The route's 409, described by the reasons it can give."""
    return {
        HTTPStatus.CONFLICT.value: {
            "model": ErrorEnvelope,
            "description": " ".join(
                _CONFLICT_DESCRIPTIONS[reason] for reason in reasons
            ),
        }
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

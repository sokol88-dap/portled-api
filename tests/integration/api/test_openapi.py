"""The OpenAPI document: the security schemes, and the security each endpoint
declares (docs/api.md#openapi)."""

from typing import TYPE_CHECKING, Any

from fastapi.testclient import TestClient

from src.config import ApiSettings

if TYPE_CHECKING:
    from conftest import IdentityProvider, OpenClient

# Each object is one way to authenticate: signing in through the provider, or a
# Bearer token obtained some other way. Both send the same access token.
ACCESS_TOKEN: list[dict[str, list[str]]] = [{"oidc": []}, {"bearerToken": []}]


# The error statuses each operation documents. Every /api/v1 operation can answer
# 422, because the owner guard refuses an owner_id in the query string. 404 means
# a record, or one a command refers to, is missing or another owner's. 409 means
# an asset identifier sent is already another asset's.
AUTHENTICATED = ["401", "403", "422", "503"]
ABOUT_A_RECORD = ["401", "403", "404", "422", "503"]
ERROR_STATUSES = {
    "GET /api/v1/auth/me": AUTHENTICATED,
    "GET /api/v1/institutions": AUTHENTICATED,
    "POST /api/v1/institutions": AUTHENTICATED,
    "GET /api/v1/institutions/{institution_id}": ABOUT_A_RECORD,
    "PATCH /api/v1/institutions/{institution_id}": ABOUT_A_RECORD,
    "GET /api/v1/accounts": AUTHENTICATED,
    "POST /api/v1/accounts": ABOUT_A_RECORD,
    "GET /api/v1/accounts/{account_id}": ABOUT_A_RECORD,
    "PATCH /api/v1/accounts/{account_id}": ABOUT_A_RECORD,
    "GET /api/v1/assets": AUTHENTICATED,
    "POST /api/v1/assets": ["401", "403", "409", "422", "503"],
    "GET /api/v1/assets/{asset_id}": ABOUT_A_RECORD,
    "PATCH /api/v1/assets/{asset_id}": ["401", "403", "404", "409", "422", "503"],
    "GET /api/v1/settings": AUTHENTICATED,
    "PATCH /api/v1/settings": AUTHENTICATED,
}


def api_operations(client: TestClient) -> dict[str, dict[str, Any]]:
    """Each operation under ``/api/v1`` by method and path, such as
    ``GET /api/v1/auth/me``."""
    schema = client.get("/openapi.json").json()
    return {
        f"{method.upper()} {path}": operation
        for path, item in schema["paths"].items()
        if path.startswith("/api/v1/")
        for method, operation in item.items()
    }


def test_the_provider_and_bearer_tokens_are_the_security_schemes(
    client: TestClient, identity_provider: IdentityProvider
) -> None:
    schema = client.get("/openapi.json").json()

    assert schema["components"]["securitySchemes"] == {
        "oidc": {
            "type": "openIdConnect",
            "openIdConnectUrl": (
                f"{identity_provider.issuer}/.well-known/openid-configuration"
            ),
        },
        "bearerToken": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"},
    }


def test_every_api_operation_declares_its_security(client: TestClient) -> None:
    security = {
        operation: details.get("security")
        for operation, details in api_operations(client).items()
    }

    assert security == dict.fromkeys(ERROR_STATUSES, ACCESS_TOKEN)


ERROR_ENVELOPE = {"$ref": "#/components/schemas/ErrorEnvelope"}


def test_every_api_operation_documents_its_errors_with_the_error_envelope(
    client: TestClient,
) -> None:
    errors = {
        operation: {
            status: response["content"]["application/json"]["schema"]
            for status, response in details["responses"].items()
            if int(status) >= 400
        }
        for operation, details in api_operations(client).items()
    }

    assert errors == {
        operation: dict.fromkeys(statuses, ERROR_ENVELOPE)
        for operation, statuses in ERROR_STATUSES.items()
    }


def test_fastapis_own_validation_error_schema_is_not_published(
    client: TestClient,
) -> None:
    schemas = client.get("/openapi.json").json()["components"]["schemas"]

    assert "HTTPValidationError" not in schemas
    assert "ValidationError" not in schemas


def test_at_the_root_the_document_names_no_server(client: TestClient) -> None:
    assert "servers" not in client.get("/openapi.json").json()


def test_under_a_path_prefix_requests_from_the_documentation_go_under_it(
    open_client: OpenClient, api_settings: ApiSettings
) -> None:
    """Try it out sends each request, with its token, to the server the document
    names. Without one, it would send them to the root of the host."""
    settings = api_settings.model_copy(
        update={"public_url": "https://ledger.example/ledger"}
    )

    schema = open_client(settings).get("https://ledger.example/openapi.json").json()

    assert schema["servers"] == [{"url": "/ledger"}]

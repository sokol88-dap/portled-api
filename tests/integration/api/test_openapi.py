"""The OpenAPI document's security schemes and per-operation security."""

from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from src.config import ApiSettings

if TYPE_CHECKING:
    from conftest import IdentityProvider, OpenClient

ACCESS_TOKEN: list[dict[str, list[str]]] = [{"oidc": []}, {"bearerToken": []}]
CORRECTIONS = "POST /api/v1/operations/{operation_id}/corrections"
UPLOAD = "POST /api/v1/imports"
DOWNLOAD = "GET /api/v1/imports/{import_id}/file"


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
    "GET /api/v1/currencies": AUTHENTICATED,
    "GET /api/v1/countries": AUTHENTICATED,
    "GET /api/v1/settings": AUTHENTICATED,
    "PATCH /api/v1/settings": AUTHENTICATED,
    "POST /api/v1/operations": ["401", "403", "404", "409", "422", "503"],
    "GET /api/v1/operations": AUTHENTICATED,
    "GET /api/v1/operations/{operation_id}": ABOUT_A_RECORD,
    CORRECTIONS: ["401", "403", "404", "409", "422", "503"],
    "POST /api/v1/balance-snapshots": ["401", "403", "404", "409", "422", "503"],
    "GET /api/v1/balance-snapshots": AUTHENTICATED,
    "GET /api/v1/positions": AUTHENTICATED,
    "GET /api/v1/lots": AUTHENTICATED,
    "GET /api/v1/portfolio/summary": AUTHENTICATED,
    "GET /api/v1/quotes": AUTHENTICATED,
    "POST /api/v1/quotes": ABOUT_A_RECORD,
    "POST /api/v1/imports": ["400", "401", "403", "404", "409", "413", "422", "503"],
    "GET /api/v1/imports": AUTHENTICATED,
    "GET /api/v1/imports/{import_id}": ABOUT_A_RECORD,
    "GET /api/v1/imports/{import_id}/items": ABOUT_A_RECORD,
    "PATCH /api/v1/imports/{import_id}/items/{item_id}": [
        "401",
        "403",
        "404",
        "409",
        "422",
        "503",
    ],
    "POST /api/v1/imports/{import_id}/commit": [
        "401",
        "403",
        "404",
        "409",
        "422",
        "503",
    ],
    "POST /api/v1/imports/{import_id}/reextract": [
        "401",
        "403",
        "404",
        "409",
        "422",
        "503",
    ],
    "GET /api/v1/imports/{import_id}/file": ["401", "403", "404", "409", "422", "503"],
}
OPERATION_TYPES = {
    "cash_in",
    "cash_out",
    "transfer",
    "fx",
    "buy",
    "sell",
    "interest",
    "dividend",
    "fee",
    "tax_withheld",
    "restrict",
    "release",
}


def api_operations(client: TestClient) -> dict[str, dict[str, Any]]:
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


def test_an_operation_is_published_as_one_of_its_variants_by_type(
    client: TestClient,
) -> None:
    body = api_operations(client)["POST /api/v1/operations"]["requestBody"]
    schema = body["content"]["application/json"]["schema"]

    assert schema["discriminator"]["propertyName"] == "type"
    assert set(schema["discriminator"]["mapping"]) == OPERATION_TYPES
    assert len(schema["oneOf"]) == len(OPERATION_TYPES)


def test_an_operations_facts_have_the_schemas_of_a_request_and_may_be_absent(
    client: TestClient,
) -> None:
    """What a client reads it can send. A reply that an Idempotency-Key replays may
    predate the field."""
    body = api_operations(client)["POST /api/v1/operations"]["requestBody"]
    sent = body["content"]["application/json"]["schema"]
    schemas = client.get("/openapi.json").json()["components"]["schemas"]

    detail = schemas["OperationDetail"]
    facts = detail["properties"]["facts"]
    assert facts["oneOf"] == sent["oneOf"]
    assert facts["discriminator"] == sent["discriminator"]
    assert "facts" not in detail["required"]
    assert "revisions" in detail["required"]
    assert "facts" not in schemas["Operation"]["properties"]


def test_fastapis_own_validation_error_schema_is_not_published(
    client: TestClient,
) -> None:
    schemas = client.get("/openapi.json").json()["components"]["schemas"]

    assert "HTTPValidationError" not in schemas
    assert "ValidationError" not in schemas


def test_each_evidence_schema_has_a_name_of_its_own(client: TestClient) -> None:
    """Two models of one name are both published under their modules' paths."""
    schemas = client.get("/openapi.json").json()["components"]["schemas"]

    of_an_item = schemas["Item"]["properties"]["evidence"]["items"]
    of_a_record = schemas["OperationDetail"]["properties"]["evidence"]["items"]
    assert of_an_item == {"$ref": "#/components/schemas/Evidence"}
    assert of_a_record == {"$ref": "#/components/schemas/RecordEvidence"}
    assert [name for name in schemas if name.endswith("__Evidence")] == []


def test_at_the_root_the_document_names_no_server(client: TestClient) -> None:
    assert "servers" not in client.get("/openapi.json").json()


def test_under_a_path_prefix_requests_from_the_documentation_go_under_it(
    open_client: OpenClient, api_settings: ApiSettings
) -> None:
    settings = api_settings.model_copy(
        update={"public_url": "https://ledger.example/ledger"}
    )

    schema = open_client(settings).get("https://ledger.example/openapi.json").json()

    assert schema["servers"] == [{"url": "/ledger"}]


def test_each_conflict_lists_only_the_reasons_its_route_gives(
    client: TestClient,
) -> None:
    operations = api_operations(client)

    conflicts = {
        operation: operations[operation]["responses"]["409"]["description"]
        for operation in (
            "POST /api/v1/assets",
            "POST /api/v1/operations",
            CORRECTIONS,
            UPLOAD,
            DOWNLOAD,
        )
    }

    assert "asset_identifier_exists" in conflicts["POST /api/v1/assets"]
    assert "insufficient_quantity" not in conflicts["POST /api/v1/assets"]
    assert "idempotency_key_reused" in conflicts["POST /api/v1/operations"]
    assert "insufficient_quantity" in conflicts["POST /api/v1/operations"]
    assert "lot_not_available" in conflicts["POST /api/v1/operations"]
    assert "asset_identifier_exists" not in conflicts["POST /api/v1/operations"]
    assert "stale_revision" not in conflicts["POST /api/v1/operations"]
    assert "stale_revision" in conflicts[CORRECTIONS]
    assert "lot_allocation_conflict" in conflicts[CORRECTIONS]
    assert "idempotency_key_reused" in conflicts[UPLOAD]
    assert "original_unavailable" not in conflicts[UPLOAD]
    assert "original_unavailable" in conflicts[DOWNLOAD]


@pytest.mark.parametrize("operation", [UPLOAD, DOWNLOAD])
def test_the_routes_that_reach_the_store_say_it_can_be_unavailable(
    client: TestClient, operation: str
) -> None:
    unavailable = api_operations(client)[operation]["responses"]["503"]

    assert "object_store_unavailable" in unavailable["description"]
    assert "identity_provider_unavailable" in unavailable["description"]


def test_an_upload_is_published_as_a_multipart_form(client: TestClient) -> None:
    body = api_operations(client)[UPLOAD]["requestBody"]
    form = body["content"]["multipart/form-data"]["schema"]

    assert body["required"] is True
    assert form["required"] == ["file"]
    assert form["properties"]["file"] == {"type": "string", "format": "binary"}
    assert set(form["properties"]) == {"file", "account_id", "language"}


def test_a_download_is_published_as_bytes(client: TestClient) -> None:
    ok = api_operations(client)[DOWNLOAD]["responses"]["200"]

    assert ok["content"] == {
        "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
    }


@pytest.mark.parametrize("operation", ["POST /api/v1/operations", CORRECTIONS])
def test_a_posted_operation_declares_the_replay_header(
    client: TestClient, operation: str
) -> None:
    created = api_operations(client)[operation]["responses"]["201"]

    assert created["headers"]["Idempotent-Replayed"]["schema"] == {
        "type": "string",
        "enum": ["true"],
    }


@pytest.mark.parametrize(
    "operation", ["GET /api/v1/currencies", "GET /api/v1/countries"]
)
def test_only_the_list_itself_declares_that_a_client_may_keep_it(
    client: TestClient, operation: str
) -> None:
    responses = api_operations(client)[operation]["responses"]

    declared = {
        status: response["headers"]["Cache-Control"]["schema"]
        for status, response in responses.items()
        if "headers" in response
    }
    assert declared == {"200": {"type": "string"}}


def test_a_shortfall_names_its_bucket_from_the_leg_buckets(client: TestClient) -> None:
    schemas = client.get("/openapi.json").json()["components"]["schemas"]

    bucket = schemas["Shortfall"]["properties"]["bucket"]
    assert bucket == schemas["Leg"]["properties"]["bucket"]
    assert schemas["Bucket"]["enum"] == ["available", "blocked", "in_transit"]


def test_a_legs_lots_may_be_absent_from_a_reply_replayed_from_before_lots(
    client: TestClient,
) -> None:
    """An Idempotency-Key replays the reply it stored, which may predate lots."""
    leg = client.get("/openapi.json").json()["components"]["schemas"]["Leg"]

    assert {"lots", "lot_status"}.isdisjoint(leg["required"])
    assert "components" in leg["required"]

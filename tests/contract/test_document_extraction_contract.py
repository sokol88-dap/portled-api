"""The internal job API and docs/contracts/document-extraction-v1.yaml agree
(docs/testing.md#contract-tests). The responses of the integration tests are
checked against the contract where they are made, as in ``test_claim.py``."""

import copy
from collections.abc import Callable
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
from fastapi import Request
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import create_async_engine

from src.api.app import create_app
from src.auth.identity import ServiceCaller
from src.common.clock import SystemClock
from src.config import ApiSettings, ObjectStoreSettings, OidcSettings
from src.db.uow import UnitOfWork
from src.imports.internal_routes import (
    CONTRACT_VERSION,
    INTERNAL_PREFIX,
    imports_internal_router,
)
from src.imports.internal_schemas import ClaimRequest, ClaimResponse
from src.imports.jobs import LeaseTerms
from src.imports.object_store import S3OriginalStore
from support.contract import api_version, contract, operation, violations

# The contract's operations that a later step routes, each removed with its step.
NOT_YET_ROUTED = {
    ("POST", "/jobs/{job_id}/heartbeat"),
    ("POST", "/jobs/{job_id}/download-url"),
    ("GET", "/jobs/{job_id}/context"),
    ("PUT", "/jobs/{job_id}/chunks/{chunk_no}"),
    ("POST", "/jobs/{job_id}/complete"),
    ("POST", "/jobs/{job_id}/fail"),
    ("POST", "/jobs/{job_id}/release"),
}
CLAIM = ("/jobs/claim", "post")
CLAIM_REQUEST = "#/components/schemas/ClaimRequest"
CLAIM_RESPONSE = "#/components/schemas/ClaimResponse"


def offline_settings() -> ApiSettings:
    """Enough to build the app: no request reaches the database or the store."""
    return ApiSettings.model_validate(
        {
            "database": {"user": "portled_api", "password": "not-a-real-secret"},
            "oidc": OidcSettings(issuer="https://identity.example/realms/portled"),
            "object_store": ObjectStoreSettings.model_validate(
                {
                    "endpoint_url": "http://portled-objectstore:3900",
                    "region": "garage",
                    "bucket": "portled-originals",
                    "access_key_id": "portled-api",
                    "secret_access_key": "not-a-real-secret",
                }
            ),
            "public_url": "https://ledger.example",
        }
    )


def contract_operations() -> set[tuple[str, str]]:
    return {
        (method.upper(), path)
        for path, operations in contract()["paths"].items()
        for method in operations
    }


async def refuse_everyone(_request: Request) -> ServiceCaller:
    raise AssertionError("no request is sent to this router")


def internal_operations(settings: ApiSettings) -> set[tuple[str, str]]:
    """The internal router's own routes, without a database or a store to reach."""
    router = imports_internal_router(
        refuse_everyone,
        UnitOfWork(create_async_engine("postgresql+asyncpg://unused/unused")),
        S3OriginalStore(settings.object_store),
        SystemClock(),
        LeaseTerms(lease=timedelta(seconds=120), presign_limit=timedelta(seconds=300)),
    )
    return {
        (method, route.path.removeprefix(INTERNAL_PREFIX))
        for route in router.routes
        if isinstance(route, APIRoute)
        for method in route.methods or ()
    }


def concrete(path: str) -> str:
    return path.replace("{job_id}", str(uuid4())).replace("{chunk_no}", "1")


def test_the_internal_routes_are_the_contracts_operations() -> None:
    settings = offline_settings()

    assert NOT_YET_ROUTED <= contract_operations()
    assert internal_operations(settings) == contract_operations() - NOT_YET_ROUTED


def test_the_app_serves_each_operation_under_the_internal_prefix() -> None:
    """Without a token, a routed operation gets 401 and a later one 404."""
    with TestClient(
        create_app(offline_settings()), base_url="https://ledger.example"
    ) as client:
        answers = {
            (method, path): client.request(
                method, f"{INTERNAL_PREFIX}{concrete(path)}"
            ).status_code
            for method, path in contract_operations()
        }

    assert answers == {
        operation: 404 if operation in NOT_YET_ROUTED else 401
        for operation in contract_operations()
    }


def test_the_api_sends_the_contracts_version() -> None:
    assert CONTRACT_VERSION == api_version()


def claim_request_example() -> dict[str, Any]:
    body = operation(*CLAIM)["requestBody"]["content"]["application/json"]
    example: dict[str, Any] = body["example"]
    return example


def claim_response_example() -> dict[str, Any]:
    body = operation(*CLAIM)["responses"]["200"]["content"]["application/json"]
    example: dict[str, Any] = body["example"]
    return example


def accepted_by(model: type[BaseModel], instance: object) -> bool:
    try:
        model.model_validate(instance)
    except ValidationError:
        return False
    return True


def test_the_claim_request_example_is_valid_in_the_contract_and_the_api() -> None:
    example = claim_request_example()

    assert violations(CLAIM_REQUEST, example) == []
    assert accepted_by(ClaimRequest, example)


def test_the_claim_response_example_is_valid_in_the_contract_and_the_api() -> None:
    example = claim_response_example()

    assert violations(CLAIM_RESPONSE, example) == []
    assert accepted_by(ClaimResponse, example)


type Change = Callable[[dict[str, Any]], None]


def extractor_field(name: str, value: object) -> Change:
    def change(request: dict[str, Any]) -> None:
        request["extractor"][name] = value

    return change


def without_extractor_field(name: str) -> Change:
    def change(request: dict[str, Any]) -> None:
        del request["extractor"][name]

    return change


def request_field(name: str, value: object) -> Change:
    def change(request: dict[str, Any]) -> None:
        request[name] = value

    return change


REFUSED_CLAIM_REQUESTS: dict[str, Change] = {
    "unknown-field": request_field("priority", 1),
    "owner-id": request_field("owner_id", "0193a6c1-0000-7000-8000-000000000001"),
    "no-job-types": request_field("job_types", []),
    "repeated-job-type": request_field(
        "job_types", ["document_extraction", "document_extraction"]
    ),
    "unknown-job-type": request_field("job_types", ["ledger_matching"]),
    "job-types-not-a-list": request_field("job_types", "document_extraction"),
    "no-extractor": lambda request: request.pop("extractor"),
    "unknown-extractor-field": extractor_field("gpu", "yes"),
    "owner-id-in-extractor": extractor_field("owner_id", "x"),
    "missing-version": without_extractor_field("reader_version"),
    "instance-id-with-a-space": extractor_field("instance_id", "pc 1"),
    "instance-id-too-long": extractor_field("instance_id", "x" * 129),
    "extractor-version-too-long": extractor_field("extractor_version", "1" * 65),
    "reader-version-too-long": extractor_field("reader_version", "1" * 33),
    "model-identifier-too-long": extractor_field("model_identifier", "m" * 129),
    "another-schema-version": extractor_field("schema_version", "2"),
    "unknown-inference-location": extractor_field("inference_location", "cloud"),
    "version-not-a-string": extractor_field("reader_version", 1),
}


@pytest.mark.parametrize(
    "change", REFUSED_CLAIM_REQUESTS.values(), ids=REFUSED_CLAIM_REQUESTS.keys()
)
def test_the_contract_and_the_api_refuse_the_same_claim_requests(
    change: Change,
) -> None:
    request = copy.deepcopy(claim_request_example())
    change(request)

    assert violations(CLAIM_REQUEST, request) != []
    assert not accepted_by(ClaimRequest, request)


ACCEPTED_CLAIM_REQUESTS: dict[str, Change] = {
    "local-model": extractor_field("inference_location", "local"),
    "longest-instance-id": extractor_field("instance_id", "a" * 128),
    "instance-id-with-dots": extractor_field("instance_id", "pc-1.extractor_2"),
    "longest-versions": extractor_field("instruction_version", "v" * 32),
    "empty-version": extractor_field("chunking_version", ""),
}


@pytest.mark.parametrize(
    "change", ACCEPTED_CLAIM_REQUESTS.values(), ids=ACCEPTED_CLAIM_REQUESTS.keys()
)
def test_the_contract_and_the_api_accept_the_same_claim_requests(
    change: Change,
) -> None:
    request = copy.deepcopy(claim_request_example())
    change(request)

    assert violations(CLAIM_REQUEST, request) == []
    assert accepted_by(ClaimRequest, request)


DOWNLOAD_URL = "#/components/schemas/DownloadUrl"
GOOD_DOWNLOAD_URL = {
    "url": "http://portled-objectstore:3900/portled-originals/owners/x?X-Amz-Expires=119",
    "expires_at": "2026-12-15T10:02:00Z",
}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("url", "x"),
        ("url", "/portled-originals/owners/x"),
        ("url", "http://portled objectstore/x"),
        ("expires_at", "x"),
        ("expires_at", "2026-12-15"),
        ("expires_at", "2026-12-15T10:02:00"),
        ("expires_at", "2026-13-15T10:02:00Z"),
    ],
    ids=[
        "not-a-url",
        "no-scheme",
        "a-space",
        "not-a-time",
        "a-date",
        "no-offset",
        "no-such-month",
    ],
)
def test_the_contract_refuses_a_malformed_url_or_time(field: str, value: str) -> None:
    """The formats the contract names are checked, not only declared."""
    assert violations(DOWNLOAD_URL, GOOD_DOWNLOAD_URL) == []
    assert violations(DOWNLOAD_URL, {**GOOD_DOWNLOAD_URL, field: value}) == [
        f"$.{field}: format"
    ]


def test_the_contract_refuses_an_id_that_is_not_a_uuid() -> None:
    assert violations("#/components/schemas/AttemptRef", {"attempt_id": "x"}) == [
        "$.attempt_id: format"
    ]

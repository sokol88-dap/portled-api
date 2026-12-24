"""The internal job API and docs/contracts/document-extraction-v1.yaml agree
(docs/testing.md#contract-tests). The responses of the integration tests are
checked against the contract where they are made, as in ``test_claim.py``."""

import copy
import json
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any, cast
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
from src.imports.core import results
from src.imports.core.retries import FailureReason, RetryPolicy
from src.imports.internal_routes import (
    CONTRACT_VERSION,
    INTERNAL_PREFIX,
    imports_internal_router,
)
from src.imports.internal_schemas import (
    AttemptRef,
    ClaimRequest,
    ClaimResponse,
    CompleteResponse,
    FailRequest,
    FailResponse,
    HeartbeatRequest,
    HeartbeatResponse,
)
from src.imports.jobs import JobQueue, LeaseTerms
from src.imports.object_store import S3OriginalStore
from support.contract import api_version, contract, operation, violations
from support.controlled_extractor import RECORDINGS as RECORDINGS_DIRECTORY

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
        JobQueue(
            UnitOfWork(create_async_engine("postgresql+asyncpg://unused/unused")),
            S3OriginalStore(settings.object_store),
            SystemClock(),
            LeaseTerms(
                lease=timedelta(seconds=120), presign_limit=timedelta(seconds=300)
            ),
            RetryPolicy(max_technical_failures=5, base_seconds=30, max_seconds=3600),
        ),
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
    assert internal_operations(offline_settings()) == contract_operations()


def test_the_app_serves_each_operation_under_the_internal_prefix() -> None:
    """Without a token, each operation gets 401."""
    with TestClient(
        create_app(offline_settings()), base_url="https://ledger.example"
    ) as client:
        answers = {
            (method, path): client.request(
                method, f"{INTERNAL_PREFIX}{concrete(path)}"
            ).status_code
            for method, path in contract_operations()
        }

    assert answers == dict.fromkeys(contract_operations(), 401)


def test_the_api_sends_the_contracts_version() -> None:
    assert CONTRACT_VERSION == api_version() == "1.1"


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


HEARTBEAT = ("/jobs/{job_id}/heartbeat", "post")
FAIL = ("/jobs/{job_id}/fail", "post")


def request_example(path: str, method: str) -> dict[str, Any]:
    body = operation(path, method)["requestBody"]["content"]["application/json"]
    example: dict[str, Any] = body["example"]
    return example


def response_example(path: str, method: str) -> dict[str, Any]:
    body = operation(path, method)["responses"]["200"]["content"]["application/json"]
    example: dict[str, Any] = body["example"]
    return example


EXAMPLES: dict[str, tuple[Callable[[], dict[str, Any]], str, type[BaseModel]]] = {
    "heartbeat-request": (
        lambda: request_example(*HEARTBEAT),
        "#/components/schemas/HeartbeatRequest",
        HeartbeatRequest,
    ),
    "heartbeat-response": (
        lambda: response_example(*HEARTBEAT),
        "#/components/schemas/HeartbeatResponse",
        HeartbeatResponse,
    ),
    "fail-request": (
        lambda: request_example(*FAIL),
        "#/components/schemas/FailRequest",
        FailRequest,
    ),
    "fail-response": (
        lambda: response_example(*FAIL),
        "#/components/schemas/FailResponse",
        FailResponse,
    ),
}


@pytest.mark.parametrize(
    ("example", "reference", "model"), EXAMPLES.values(), ids=EXAMPLES.keys()
)
def test_each_example_is_valid_in_the_contract_and_the_api(
    example: Callable[[], dict[str, Any]], reference: str, model: type[BaseModel]
) -> None:
    assert violations(reference, example()) == []
    assert accepted_by(model, example())


def test_the_api_knows_every_failure_reason_of_the_contract() -> None:
    reasons = contract()["components"]["schemas"]["FailureReason"]["enum"]

    assert [reason.value for reason in FailureReason] == reasons


ATTEMPT_ID = "0193b0ab-0d10-7c22-8e11-2a3b4c5d6e7f"
OWNER_ID = "0193a6c1-0000-7000-8000-000000000001"
# Each request body of this step, refused by both, or accepted by both.
JOB_REQUEST_BODIES: dict[str, tuple[str, type[BaseModel], dict[str, Any], bool]] = {
    "heartbeat-without-total": (
        "HeartbeatRequest",
        HeartbeatRequest,
        {"attempt_id": ATTEMPT_ID, "phase": "reading"},
        True,
    ),
    "heartbeat-null-total": (
        "HeartbeatRequest",
        HeartbeatRequest,
        {"attempt_id": ATTEMPT_ID, "phase": "checking", "chunks_total": None},
        True,
    ),
    "heartbeat-most-chunks": (
        "HeartbeatRequest",
        HeartbeatRequest,
        {"attempt_id": ATTEMPT_ID, "phase": "extracting", "chunks_total": 1000},
        True,
    ),
    "heartbeat-no-chunks": (
        "HeartbeatRequest",
        HeartbeatRequest,
        {"attempt_id": ATTEMPT_ID, "phase": "extracting", "chunks_total": 0},
        False,
    ),
    "heartbeat-too-many-chunks": (
        "HeartbeatRequest",
        HeartbeatRequest,
        {"attempt_id": ATTEMPT_ID, "phase": "extracting", "chunks_total": 1001},
        False,
    ),
    "heartbeat-total-a-boolean": (
        "HeartbeatRequest",
        HeartbeatRequest,
        {"attempt_id": ATTEMPT_ID, "phase": "extracting", "chunks_total": True},
        False,
    ),
    "heartbeat-total-a-string": (
        "HeartbeatRequest",
        HeartbeatRequest,
        {"attempt_id": ATTEMPT_ID, "phase": "extracting", "chunks_total": "3"},
        False,
    ),
    "heartbeat-stage-not-a-phase": (
        "HeartbeatRequest",
        HeartbeatRequest,
        {"attempt_id": ATTEMPT_ID, "phase": "review"},
        False,
    ),
    "heartbeat-no-attempt": (
        "HeartbeatRequest",
        HeartbeatRequest,
        {"phase": "reading"},
        False,
    ),
    "heartbeat-owner-id": (
        "HeartbeatRequest",
        HeartbeatRequest,
        {"attempt_id": ATTEMPT_ID, "phase": "reading", "owner_id": OWNER_ID},
        False,
    ),
    "attempt-ref": ("AttemptRef", AttemptRef, {"attempt_id": ATTEMPT_ID}, True),
    "attempt-ref-unknown-field": (
        "AttemptRef",
        AttemptRef,
        {"attempt_id": ATTEMPT_ID, "graceful": True},
        False,
    ),
    "attempt-ref-empty": ("AttemptRef", AttemptRef, {}, False),
    "fail-without-detail": (
        "FailRequest",
        FailRequest,
        {"attempt_id": ATTEMPT_ID, "reason": "original_not_found"},
        True,
    ),
    "fail-longest-detail": (
        "FailRequest",
        FailRequest,
        {"attempt_id": ATTEMPT_ID, "reason": "model_refused", "detail_code": "d" * 64},
        True,
    ),
    "fail-unknown-reason": (
        "FailRequest",
        FailRequest,
        {"attempt_id": ATTEMPT_ID, "reason": "lease_expired"},
        False,
    ),
    "fail-detail-too-long": (
        "FailRequest",
        FailRequest,
        {"attempt_id": ATTEMPT_ID, "reason": "model_refused", "detail_code": "d" * 65},
        False,
    ),
    "fail-detail-a-message": (
        "FailRequest",
        FailRequest,
        {
            "attempt_id": ATTEMPT_ID,
            "reason": "model_unavailable",
            "detail_code": "Timed out",
        },
        False,
    ),
    "fail-detail-starts-with-a-digit": (
        "FailRequest",
        FailRequest,
        {"attempt_id": ATTEMPT_ID, "reason": "model_unavailable", "detail_code": "529"},
        False,
    ),
    "fail-owner-id": (
        "FailRequest",
        FailRequest,
        {"attempt_id": ATTEMPT_ID, "reason": "corrupt_file", "owner_id": OWNER_ID},
        False,
    ),
}


@pytest.mark.parametrize(
    ("schema_name", "model", "body", "accepted"),
    JOB_REQUEST_BODIES.values(),
    ids=JOB_REQUEST_BODIES.keys(),
)
def test_the_contract_and_the_api_agree_on_each_job_request(
    schema_name: str, model: type[BaseModel], body: dict[str, Any], accepted: bool
) -> None:
    in_contract = violations(f"#/components/schemas/{schema_name}", body) == []

    assert (in_contract, accepted_by(model, body)) == (accepted, accepted)


CHUNKS = ("/jobs/{job_id}/chunks/{chunk_no}", "put")
COMPLETE = ("/jobs/{job_id}/complete", "post")
SCHEMAS = "#/components/schemas"
# Each object schema of a chunk and a completion, with the API's model of it.
RESULT_MODELS: dict[str, type[BaseModel]] = {
    f"{SCHEMAS}/ChunkResult": results.ChunkResult,
    f"{SCHEMAS}/CarryContext": results.CarryContext,
    f"{SCHEMAS}/CarryContext/properties/column_meanings/items": results.ColumnMeaning,
    f"{SCHEMAS}/NumberConvention": results.NumberConvention,
    f"{SCHEMAS}/DateConvention": results.DateConvention,
    f"{SCHEMAS}/Fragment": results.Fragment,
    f"{SCHEMAS}/BoundingBox": results.BoundingBox,
    f"{SCHEMAS}/Cell": results.Cell,
    f"{SCHEMAS}/DraftSection": results.DraftSection,
    f"{SCHEMAS}/DraftAccount": results.DraftAccount,
    f"{SCHEMAS}/DraftItem": results.DraftItem,
    f"{SCHEMAS}/DraftComponent": results.DraftComponent,
    f"{SCHEMAS}/DraftTerms": results.DraftTerms,
    f"{SCHEMAS}/DraftTerms/properties/expected_payments/items": (
        results.DraftExpectedPayment
    ),
    f"{SCHEMAS}/EvidenceCite": results.EvidenceCite,
    f"{SCHEMAS}/ExtractorIssue": results.ExtractorIssue,
    f"{SCHEMAS}/SkippedRegion": results.SkippedRegion,
    f"{SCHEMAS}/Usage": results.Usage,
    f"{SCHEMAS}/CompleteRequest": results.CompleteRequest,
    f"{SCHEMAS}/DocumentSummary": results.DocumentSummary,
    f"{SCHEMAS}/DocumentSummary/properties/period/oneOf/0": results.Period,
    f"{SCHEMAS}/Coverage": results.Coverage,
}


def member(container: Any, key: str) -> Any:
    """A list's item or an object's member, of decoded JSON or YAML."""
    if isinstance(container, list):
        return cast(list[object], container)[int(key)]
    return cast(dict[str, object], container)[key]


def resolved(pointer: str) -> dict[str, Any]:
    found: Any = contract()
    for part in pointer.removeprefix("#/").split("/"):
        found = member(found, part)
    return cast(dict[str, Any], found)


def object_schemas(pointer: str) -> Iterator[str]:
    """``pointer`` and every object schema inside it, by ``$ref`` or inline."""
    found = resolved(pointer)
    if "$ref" in found:
        yield from object_schemas(found["$ref"])
        return
    if "properties" in found:
        yield pointer
        for name in found["properties"]:
            yield from object_schemas(f"{pointer}/properties/{name}")
    if "items" in found:
        yield from object_schemas(f"{pointer}/items")
    for index in range(len(found.get("oneOf", []))):
        yield from object_schemas(f"{pointer}/oneOf/{index}")


def test_a_model_stands_for_every_object_schema_of_a_chunk_and_a_completion() -> None:
    found = {
        *object_schemas(f"{SCHEMAS}/ChunkResult"),
        *object_schemas(f"{SCHEMAS}/CompleteRequest"),
    }

    assert found == set(RESULT_MODELS)


@pytest.mark.parametrize(
    ("pointer", "model"),
    RESULT_MODELS.items(),
    ids=[pointer.removeprefix(f"{SCHEMAS}/") for pointer in RESULT_MODELS],
)
def test_each_result_model_has_its_schemas_fields(
    pointer: str, model: type[BaseModel]
) -> None:
    """The same fields, the same required ones, and no other field accepted."""
    found = resolved(pointer)

    assert set(model.model_fields) == set(found["properties"])
    assert {
        name for name, field in model.model_fields.items() if field.is_required()
    } == set(found.get("required", []))
    assert (model.model_config.get("extra"), found.get("additionalProperties")) == (
        "forbid",
        False,
    )


def chunk_example() -> dict[str, Any]:
    return copy.deepcopy(request_example(*CHUNKS))


def complete_example() -> dict[str, Any]:
    return copy.deepcopy(request_example(*COMPLETE))


def at(path: str, value: object) -> Change:
    """Set the value at a dotted path, such as ``items.0.evidence``."""

    def change(body: dict[str, Any]) -> None:
        *inner, last = path.split(".")
        parent = parent_of(body, inner)
        if isinstance(parent, list):
            cast(list[object], parent)[int(last)] = value
        else:
            cast(dict[str, object], parent)[last] = value

    return change


def without(path: str) -> Change:
    def change(body: dict[str, Any]) -> None:
        *inner, last = path.split(".")
        del cast(dict[str, object], parent_of(body, inner))[last]

    return change


def parent_of(body: dict[str, Any], path: list[str]) -> Any:
    found: Any = body
    for part in path:
        found = member(found, part)
    return found


def evidence(count: int) -> list[dict[str, Any]]:
    return [{"fields": ["amount"], "fragment_refs": ["f8"], "excerpt": "20.00"}] * count


def items(count: int) -> list[dict[str, Any]]:
    item = chunk_example()["items"][0]
    return [{**item, "item_no": number} for number in range(1, count + 1)]


# A chunk changed one way, and whether both the contract and the API accept it.
CHUNK_BODIES: dict[str, tuple[Change, bool]] = {
    "as-is": (lambda body: None, True),
    "unknown-field": (at("model", "x"), False),
    "owner-id": (at("owner_id", OWNER_ID), False),
    "owner-id-in-an-item": (at("items.0.owner_id", OWNER_ID), False),
    "no-usage": (without("usage"), False),
    "chunk-no-zero": (at("chunk_no", 0), False),
    "last-chunk-no": (at("chunk_no", 1000), True),
    "chunk-no-too-large": (at("chunk_no", 1001), False),
    "chunk-no-a-string": (at("chunk_no", "1"), False),
    "chunk-no-a-boolean": (at("chunk_no", True), False),
    "attempt-not-a-uuid": (at("attempt_id", "x"), False),
    "empty-locator": (at("locator", ""), False),
    "longest-locator": (at("locator", "l" * 200), True),
    "locator-too-long": (at("locator", "l" * 201), False),
    "no-carry-out": (without("carry_out"), False),
    "carry-out-null": (at("carry_out", None), False),
    "carry-without-currency": (without("carry_out.currency"), False),
    "carry-currency-null": (at("carry_out.currency", None), True),
    "no-thousands-separator": (
        at("carry_out.number_convention.thousands_separator", None),
        True,
    ),
    "apostrophe-separator": (
        at("carry_out.number_convention.thousands_separator", "'"),
        True,
    ),
    "unknown-separator": (
        at("carry_out.number_convention.thousands_separator", "_"),
        False,
    ),
    "unknown-date-order": (at("carry_out.date_convention.order", "DYM"), False),
    "unknown-column-meaning": (
        at("carry_out.column_meanings.0.meaning", "date"),
        False,
    ),
    "longest-fragment-text": (at("fragments.0.text", "t" * 4000), True),
    "fragment-text-too-long": (at("fragments.0.text", "t" * 4001), False),
    "unknown-fragment-kind": (at("fragments.0.kind", "image"), False),
    "ocr-a-string": (at("fragments.0.ocr", "false"), False),
    "fragment-without-cells": (without("fragments.0.cells"), True),
    "fragment-cells-null": (at("fragments.0.cells", None), False),
    "page-zero": (at("fragments.0.page", 0), False),
    "page-null": (at("fragments.0.page", None), True),
    "lower-case-cell-range": (at("fragments.0.cell_range", "a8:d8"), False),
    "one-cell-range": (at("fragments.0.cell_range", "A8"), True),
    "ocr-confidence-over-100": (at("fragments.0.ocr_confidence_pct", 101), False),
    "bbox": (
        at("fragments.0.bbox", {"x0": "1", "y0": "2.5", "x1": "3", "y1": "4"}),
        True,
    ),
    "bbox-number": (
        at("fragments.0.bbox", {"x0": 1, "y0": "2.5", "x1": "3", "y1": "4"}),
        False,
    ),
    "unknown-value-type": (at("fragments.0.cells.0.value_type", "formula"), False),
    "ref-with-dots-and-colons": (at("fragments.0.ref", "p3-t17:a.b_c"), True),
    "ref-starting-with-a-hyphen": (at("fragments.0.ref", "-f8"), False),
    "longest-ref": (at("fragments.0.ref", "f" * 64), True),
    "ref-too-long": (at("fragments.0.ref", "f" * 65), False),
    "section-title-null": (at("sections.0.title", None), True),
    "too-many-section-accounts": (
        at("sections.0.account_refs", ["dep-01"] * 51),
        False,
    ),
    "number-tail-too-long": (at("accounts.0.number_tail", "12345"), False),
    "suggested-account": (at("accounts.0.suggested_account_id", ATTEMPT_ID), True),
    "suggested-account-not-a-uuid": (
        at("accounts.0.suggested_account_id", "dep-01"),
        False,
    ),
    "item-no-500": (at("items.0.item_no", 500), True),
    "item-no-501": (at("items.0.item_no", 501), False),
    "unknown-item-kind": (at("items.0.kind", "transfer"), False),
    "item-type-null": (at("items.0.type", None), True),
    "unknown-item-type": (at("items.0.type", "salary"), False),
    "negative-amount": (at("items.0.amount", "-0.5"), True),
    "whole-amount": (at("items.0.amount", "20"), True),
    "amount-with-an-exponent": (at("items.0.amount", "2e1"), False),
    "amount-with-a-trailing-point": (at("items.0.amount", "20."), False),
    "amount-with-a-plus": (at("items.0.amount", "+20.00"), False),
    "amount-a-number": (at("items.0.amount", 20), False),
    "lower-case-currency": (at("items.0.currency", "gel"), False),
    "date-as-printed": (at("items.0.booked_on", "31.10.2026"), False),
    "terms": (
        at(
            "items.0.terms",
            {
                "rate": "4.5",
                "rate_unit": "percent_per_year",
                "expected_payments": [
                    {
                        "due_on": "2026-11-30",
                        "amount": "20.00",
                        "currency": "GEL",
                        "kind": "interest",
                    }
                ],
            },
        ),
        True,
    ),
    "unknown-rate-unit": (at("items.0.terms", {"rate_unit": "percent"}), False),
    "component": (
        at(
            "items.0.components",
            [{"component": "fee", "amount": "1", "currency": "GEL"}],
        ),
        True,
    ),
    "no-evidence": (at("items.0.evidence", []), False),
    "most-evidence": (at("items.0.evidence", evidence(10)), True),
    "too-much-evidence": (at("items.0.evidence", evidence(11)), False),
    "evidence-without-fields": (at("items.0.evidence.0.fields", []), False),
    "evidence-field-twice": (
        at("items.0.evidence.0.fields", ["amount", "amount"]),
        False,
    ),
    "evidence-for-the-description": (
        at("items.0.evidence.0.fields", ["description"]),
        False,
    ),
    "too-many-fragment-refs": (
        at("items.0.evidence.0.fragment_refs", ["f8"] * 11),
        False,
    ),
    "empty-excerpt": (at("items.0.evidence.0.excerpt", ""), False),
    "longest-excerpt": (at("items.0.evidence.0.excerpt", "e" * 1000), True),
    "excerpt-too-long": (at("items.0.evidence.0.excerpt", "e" * 1001), False),
    "extractor-issue": (
        at(
            "items.0.extractor_issues",
            [{"code": "ambiguous_layout", "fields": ["amount"]}],
        ),
        True,
    ),
    "unknown-extractor-issue": (
        at("items.0.extractor_issues", [{"code": "looks_odd", "fields": ["x"]}]),
        False,
    ),
    "most-items": (at("items", items(500)), True),
    "too-many-items": (at("items", items(501)), False),
    "skipped-region": (
        at("skipped_regions", [{"locator": "p2", "reason": "image_without_text"}]),
        True,
    ),
    "negative-tokens": (at("usage.input_tokens", -1), False),
}


@pytest.mark.parametrize(
    ("change", "accepted"), CHUNK_BODIES.values(), ids=CHUNK_BODIES.keys()
)
def test_the_contract_and_the_api_agree_on_each_chunk(
    change: Change, accepted: bool
) -> None:
    body = chunk_example()
    change(body)
    in_contract = violations(f"{SCHEMAS}/ChunkResult", body) == []

    assert (in_contract, accepted_by(results.ChunkResult, body)) == (accepted, accepted)


COMPLETE_BODIES: dict[str, tuple[Change, bool]] = {
    "as-is": (lambda body: None, True),
    "unknown-field": (at("item_count", 1), False),
    "owner-id": (at("owner_id", OWNER_ID), False),
    "no-chunks": (at("chunk_count", 0), False),
    "most-chunks": (at("chunk_count", 1000), True),
    "unknown-format": (at("document.detected_format", "docx"), False),
    "only-the-format": (at("document", {"detected_format": "pdf"}), True),
    "language-null": (at("document.language", None), True),
    "three-letter-language": (at("document.language", "eng"), False),
    "period-null": (at("document.period", None), True),
    "period-without-end": (without("document.period.end"), False),
    "negative-coverage": (at("coverage.units_read", -1), False),
    "no-coverage": (without("coverage"), False),
}


@pytest.mark.parametrize(
    ("change", "accepted"), COMPLETE_BODIES.values(), ids=COMPLETE_BODIES.keys()
)
def test_the_contract_and_the_api_agree_on_each_completion(
    change: Change, accepted: bool
) -> None:
    body = complete_example()
    change(body)
    in_contract = violations(f"{SCHEMAS}/CompleteRequest", body) == []

    assert (in_contract, accepted_by(results.CompleteRequest, body)) == (
        accepted,
        accepted,
    )


def test_the_complete_response_example_is_valid_in_the_contract_and_the_api() -> None:
    example = response_example(*COMPLETE)

    assert violations(f"{SCHEMAS}/CompleteResponse", example) == []
    assert accepted_by(CompleteResponse, example)


RECORDINGS = sorted(RECORDINGS_DIRECTORY.glob("*/*.json"))
# How an extraction ends. Every other recording is one of its chunks.
ENDINGS: dict[str, type[BaseModel]] = {
    "complete": results.CompleteRequest,
    "fail": FailRequest,
}


@pytest.mark.parametrize(
    "path",
    RECORDINGS,
    ids=[path.relative_to(RECORDINGS_DIRECTORY).as_posix() for path in RECORDINGS],
)
def test_each_recording_is_valid_in_the_contract_and_the_api(path: Path) -> None:
    body = json.loads(path.read_text())
    model = ENDINGS.get(path.stem, results.ChunkResult)

    assert violations(f"{SCHEMAS}/{model.__name__}", body) == []
    assert accepted_by(model, body)


# What the contract accepts and the API refuses, because PostgreSQL can't store it:
# a NUL character in text, and an integer past its integer columns.
POSTGRESQL_REFUSALS: dict[
    str, tuple[str, type[BaseModel], Callable[[], Any], Change]
] = {
    "nul-in-fragment-text": (
        "ChunkResult",
        results.ChunkResult,
        chunk_example,
        at("fragments.0.text", "20.00\x00"),
    ),
    "nul-in-a-cell": (
        "ChunkResult",
        results.ChunkResult,
        chunk_example,
        at("fragments.0.cells.0.value", "\x00"),
    ),
    "nul-in-an-issue-field": (
        "ChunkResult",
        results.ChunkResult,
        chunk_example,
        at(
            "items.0.extractor_issues",
            [{"code": "ambiguous_layout", "fields": ["\x00"]}],
        ),
    ),
    "row-past-an-integer": (
        "ChunkResult",
        results.ChunkResult,
        chunk_example,
        at("fragments.0.row_start", 2_147_483_648),
    ),
    "nul-in-the-institution-hint": (
        "CompleteRequest",
        results.CompleteRequest,
        complete_example,
        at("document.institution_hint", "Bank A\x00"),
    ),
    "nul-in-a-version": (
        "ClaimRequest",
        ClaimRequest,
        lambda: copy.deepcopy(claim_request_example()),
        extractor_field("model_identifier", "controlled\x00"),
    ),
}


@pytest.mark.parametrize(
    ("schema_name", "model", "example", "change"),
    POSTGRESQL_REFUSALS.values(),
    ids=POSTGRESQL_REFUSALS.keys(),
)
def test_the_api_refuses_what_postgresql_cannot_store(
    schema_name: str,
    model: type[BaseModel],
    example: Callable[[], Any],
    change: Change,
) -> None:
    body = example()
    change(body)

    assert violations(f"{SCHEMAS}/{schema_name}", body) == []
    assert not accepted_by(model, body)

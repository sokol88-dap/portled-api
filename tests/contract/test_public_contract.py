"""The public API and docs/contracts/portled-api-v1.json agree
(docs/testing.md#contract-tests)."""

import copy
import json
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.openapi import PUBLIC_CONTRACT_VERSION
from src.config import ApiSettings, ExtractorAccessSettings, OidcSettings
from support.public_contract import (
    COMMAND,
    CONTRACT_FILE,
    contract_bytes,
    offline_settings,
    public_contract,
)


def another_deployment() -> ApiSettings:
    """Another issuer, public URL, clients and upload limit, under a path prefix."""
    return offline_settings().model_copy(
        update={
            "oidc": OidcSettings(
                issuer="https://sign-in.example/realms/ledger",
                user_clients=["another-documentation", "another-cli"],
                swagger_client_id="another-documentation",
            ),
            "extractor": ExtractorAccessSettings(client_ids=["another-extractor"]),
            "public_url": "https://ledger.example/ledger",
            "max_upload_bytes": 1_024,
        }
    )


@pytest.fixture(scope="module")
def contract() -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(CONTRACT_FILE.read_bytes()))


def operations(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        f"{method.upper()} {path}": operation
        for path, item in document["paths"].items()
        for method, operation in item.items()
    }


def test_the_file_is_the_contract_of_the_app() -> None:
    # Compared outside the assert: pytest would diff the whole of both.
    is_current = CONTRACT_FILE.read_bytes() == contract_bytes(
        create_app(offline_settings())
    )

    assert is_current, (
        f"{CONTRACT_FILE.name} isn't the contract of this code. If the API was meant"
        " to change, raise PUBLIC_CONTRACT_VERSION (docs/api.md#openapi), run"
        f" `{COMMAND}` and read the diff."
    )


def test_two_deployments_have_the_same_contract() -> None:
    one, other = create_app(offline_settings()), create_app(another_deployment())

    assert one.openapi() != other.openapi()
    assert public_contract(one) == public_contract(other)


def test_the_running_document_keeps_what_the_contract_leaves_out() -> None:
    app = create_app(another_deployment())
    before = copy.deepcopy(app.openapi())

    public_contract(app)

    assert app.openapi() == before
    assert before["servers"] == [{"url": "/ledger"}]
    assert "oidc" in before["components"]["securitySchemes"]


def test_the_file_names_no_deployment(contract: dict[str, Any]) -> None:
    assert "servers" not in contract
    assert "openIdConnectUrl" not in CONTRACT_FILE.read_text(encoding="utf-8")


def test_the_file_holds_the_public_routes_and_readiness_only(
    contract: dict[str, Any],
) -> None:
    outside = [path for path in contract["paths"] if not path.startswith("/api/v1/")]

    assert outside == ["/health/ready"]


def test_every_api_operation_requires_an_access_token(
    contract: dict[str, Any],
) -> None:
    without_one = [
        name
        for name, operation in operations(contract).items()
        if "/api/v1/" in name and operation.get("security") != [{"bearerToken": []}]
    ]

    assert without_one == []


def test_every_security_entry_names_a_scheme_the_file_defines(
    contract: dict[str, Any],
) -> None:
    requirements = contract.get("security", []) + [
        requirement
        for operation in operations(contract).values()
        for requirement in operation.get("security", [])
    ]

    named = {scheme for requirement in requirements for scheme in requirement}
    assert named == set(contract["components"]["securitySchemes"])


def test_the_file_has_the_contracts_version(contract: dict[str, Any]) -> None:
    assert contract["info"]["version"] == PUBLIC_CONTRACT_VERSION


def test_the_running_api_names_the_contracts_version() -> None:
    with TestClient(
        create_app(another_deployment()), base_url="https://ledger.example"
    ) as client:
        document = client.get("/openapi.json").json()

    assert document["info"]["version"] == PUBLIC_CONTRACT_VERSION


def test_every_schema_has_a_name_of_its_own() -> None:
    """A client's types have these names, so a generated one would break it later."""
    names = public_contract(create_app(offline_settings()))["components"]["schemas"]

    used_both_ways = {
        name.removesuffix("-Input").removesuffix("-Output")
        for name in names
        if name.endswith(("-Input", "-Output"))
    }
    sharing_a_name = {name.replace("__", ".") for name in names if "__" in name}

    assert not used_both_ways, (
        "A request and an answer each need a model of their own, but both use"
        f" {sorted(used_both_ways)}."
    )
    assert not sharing_a_name, (
        f"Models that share a name with another: {sorted(sharing_a_name)}. Rename one."
    )

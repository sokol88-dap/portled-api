"""An owner's institutions over HTTP: create, fetch, list with filters and change
(docs/api.md#catalog-and-settings)."""

from typing import TYPE_CHECKING

import httpx2
import pytest
from fastapi.testclient import TestClient

from src.common.ids import new_id

if TYPE_CHECKING:
    from conftest import IdentityProvider

INSTITUTIONS = "/api/v1/institutions"
BANK_A = {"name": "Bank A", "type": "bank", "country": "GE"}


def invalid_fields(response: httpx2.Response) -> tuple[int, list[dict[str, str]]]:
    fields: list[dict[str, str]] = response.json()["error"]["fields"]
    return response.status_code, fields


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def bank_a(client: TestClient, alice: dict[str, str]) -> str:
    """The ID of Alice's Bank A."""
    response = client.post(INSTITUTIONS, json=BANK_A, headers=alice)
    assert response.status_code == 201, response.text
    institution_id: str = response.json()["id"]
    return institution_id


def test_an_owner_creates_an_institution_and_fetches_it(
    client: TestClient, alice: dict[str, str]
) -> None:
    created = client.post(INSTITUTIONS, json=BANK_A, headers=alice)

    fetched = client.get(f"{INSTITUTIONS}/{created.json()['id']}", headers=alice)

    assert created.status_code == 201
    assert fetched.status_code == 200
    assert fetched.json() == created.json() == {"id": created.json()["id"], **BANK_A}


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ({}, ["Bank A", "Broker B", "Bank C"]),
        ({"country": "GE"}, ["Bank A", "Broker B"]),
        ({"type": "bank"}, ["Bank A", "Bank C"]),
        ({"country": "GE", "type": "broker"}, ["Broker B"]),
        ({"country": "CA", "type": "broker"}, []),
    ],
    ids=["all", "country", "type", "country-and-type", "none-match"],
)
def test_the_list_filters_by_country_and_type(
    client: TestClient,
    alice: dict[str, str],
    query: dict[str, str],
    expected: list[str],
) -> None:
    for body in (
        BANK_A,
        {"name": "Broker B", "type": "broker", "country": "GE"},
        {"name": "Bank C", "type": "bank", "country": "CA"},
    ):
        client.post(INSTITUTIONS, json=body, headers=alice)

    response = client.get(INSTITUTIONS, params=query, headers=alice)

    assert response.status_code == 200
    assert [institution["name"] for institution in response.json()] == expected


@pytest.mark.parametrize(
    ("query", "field"),
    [
        ({"country": "XX"}, {"path": "country", "reason": "unknown_country"}),
        ({"country": "ge"}, {"path": "country", "reason": "string_pattern_mismatch"}),
        ({"typ": "bank"}, {"path": "typ", "reason": "extra_forbidden"}),
    ],
    ids=["unknown-country", "lowercase-country", "unknown-filter"],
)
def test_an_invalid_filter_is_refused(
    client: TestClient,
    alice: dict[str, str],
    bank_a: str,
    query: dict[str, str],
    field: dict[str, str],
) -> None:
    response = client.get(INSTITUTIONS, params=query, headers=alice)

    assert invalid_fields(response) == (422, [field])


def test_a_change_sets_only_the_fields_sent_and_keeps_the_id(
    client: TestClient, alice: dict[str, str], bank_a: str
) -> None:
    response = client.patch(
        f"{INSTITUTIONS}/{bank_a}", json={"name": "Bank A Georgia"}, headers=alice
    )

    assert response.status_code == 200
    assert response.json() == {**BANK_A, "id": bank_a, "name": "Bank A Georgia"}
    assert client.get(f"{INSTITUTIONS}/{bank_a}", headers=alice).json() == (
        response.json()
    )


def test_an_empty_change_returns_the_institution_unchanged(
    client: TestClient, alice: dict[str, str], bank_a: str
) -> None:
    response = client.patch(f"{INSTITUTIONS}/{bank_a}", json={}, headers=alice)

    assert response.status_code == 200
    assert response.json() == {"id": bank_a, **BANK_A}


@pytest.mark.parametrize("field", ["name", "type", "country"])
def test_a_change_cannot_clear_a_field(
    client: TestClient, alice: dict[str, str], bank_a: str, field: str
) -> None:
    response = client.patch(
        f"{INSTITUTIONS}/{bank_a}", json={field: None}, headers=alice
    )

    status, fields = invalid_fields(response)
    assert status == 422
    assert [error["path"] for error in fields] == [field]


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({**BANK_A, "country": "XX"}, {"path": "country", "reason": "unknown_country"}),
        (
            {**BANK_A, "country": "ge"},
            {"path": "country", "reason": "string_pattern_mismatch"},
        ),
        ({**BANK_A, "type": "casino"}, {"path": "type", "reason": "literal_error"}),
        ({**BANK_A, "name": ""}, {"path": "name", "reason": "string_too_short"}),
        (
            {**BANK_A, "name": "Bank\u0000A"},
            {"path": "name", "reason": "string_pattern_mismatch"},
        ),
        ({"name": "Bank A", "type": "bank"}, {"path": "country", "reason": "missing"}),
    ],
    ids=[
        "unknown-country",
        "lowercase-country",
        "unknown-type",
        "empty-name",
        "nul-in-name",
        "no-country",
    ],
)
def test_an_invalid_institution_is_refused(
    client: TestClient,
    alice: dict[str, str],
    body: dict[str, str],
    field: dict[str, str],
) -> None:
    response = client.post(INSTITUTIONS, json=body, headers=alice)

    assert invalid_fields(response) == (422, [field])


def test_a_change_to_an_unknown_country_is_refused(
    client: TestClient, alice: dict[str, str], bank_a: str
) -> None:
    response = client.patch(
        f"{INSTITUTIONS}/{bank_a}", json={"country": "XX"}, headers=alice
    )

    assert invalid_fields(response) == (
        422,
        [{"path": "country", "reason": "unknown_country"}],
    )


@pytest.mark.parametrize("method", ["GET", "PATCH"])
def test_an_institution_that_does_not_exist_gets_404(
    client: TestClient, alice: dict[str, str], method: str
) -> None:
    response = client.request(
        method, f"{INSTITUTIONS}/{new_id()}", json={}, headers=alice
    )

    assert response.status_code == 404
    assert response.json()["error"]["reason"] == "not_found"


def test_without_a_token_the_catalog_gets_401(client: TestClient) -> None:
    response = client.get(INSTITUTIONS)

    assert response.status_code == 401

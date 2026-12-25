"""The currencies and countries that the API takes, over HTTP."""

from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.db.uow import UnitOfWork
from src.imports.core.currencies import CURRENCIES

if TYPE_CHECKING:
    from conftest import IdentityProvider

CURRENCY_LIST = "/api/v1/currencies"
COUNTRY_LIST = "/api/v1/countries"
LISTS = pytest.mark.parametrize(
    "path", [CURRENCY_LIST, COUNTRY_LIST], ids=["currencies", "countries"]
)
ENDS = pytest.mark.parametrize("position", [0, -1], ids=["first", "last"])


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


def listed(
    client: TestClient, path: str, headers: dict[str, str]
) -> list[dict[str, object]]:
    response = client.get(path, headers=headers)
    assert response.status_code == 200, response.text
    entries: list[dict[str, object]] = response.json()
    return entries


@pytest.mark.parametrize(
    "currency",
    [
        {"code": "BHD", "name": "Bahraini Dinar", "minor_units": 3},
        {"code": "GEL", "name": "Lari", "minor_units": 2},
        {"code": "JPY", "name": "Yen", "minor_units": 0},
        {"code": "XAU", "name": "Gold", "minor_units": None},
    ],
    ids=["three-minor-units", "two-minor-units", "no-minor-unit", "none-stated"],
)
def test_a_currency_has_its_code_name_and_minor_units(
    client: TestClient, alice: dict[str, str], currency: dict[str, object]
) -> None:
    currencies = listed(client, CURRENCY_LIST, alice)

    assert [entry for entry in currencies if entry["code"] == currency["code"]] == [
        currency
    ]


@pytest.mark.parametrize(
    "country",
    [
        {"code": "CI", "name": "Côte d'Ivoire"},
        {"code": "GE", "name": "Georgia"},
        {"code": "TR", "name": "Türkiye"},
    ],
    ids=["CI", "GE", "TR"],
)
def test_a_country_has_its_code_and_name(
    client: TestClient, alice: dict[str, str], country: dict[str, object]
) -> None:
    countries = listed(client, COUNTRY_LIST, alice)

    assert [entry for entry in countries if entry["code"] == country["code"]] == [
        country
    ]


@LISTS
def test_a_list_is_in_order_of_code(
    client: TestClient, alice: dict[str, str], path: str
) -> None:
    codes = [str(entry["code"]) for entry in listed(client, path, alice)]

    assert codes == sorted(codes)


def test_the_currencies_are_those_a_review_accepts(
    client: TestClient, alice: dict[str, str]
) -> None:
    codes = [entry["code"] for entry in listed(client, CURRENCY_LIST, alice)]

    assert len(codes) == 176
    assert set(codes) == CURRENCIES


async def test_the_countries_are_all_that_the_api_checks_a_code_against(
    client: TestClient, alice: dict[str, str], api_uow: UnitOfWork
) -> None:
    async with api_uow.system_transaction() as session:
        accepted = set(
            await session.scalars(text("SELECT code FROM portled.ref_countries"))
        )

    codes = [entry["code"] for entry in listed(client, COUNTRY_LIST, alice)]

    assert len(codes) == 249
    assert set(codes) == accepted


@LISTS
def test_a_client_may_keep_a_list_for_a_day(
    client: TestClient, alice: dict[str, str], path: str
) -> None:
    response = client.get(path, headers=alice)

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, max-age=86400"


@LISTS
def test_without_a_token_a_list_gets_401_that_no_client_may_keep_for_a_day(
    client: TestClient, path: str
) -> None:
    response = client.get(path)

    assert response.status_code == 401
    assert response.json()["error"]["reason"] == "not_authenticated"
    assert "Cache-Control" not in response.headers


@LISTS
def test_a_list_refuses_an_owner_id(
    client: TestClient, alice: dict[str, str], path: str
) -> None:
    response = client.get(path, params={"owner_id": "boris"}, headers=alice)

    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [
        {"path": "owner_id", "reason": "owner_override_forbidden"}
    ]
    assert "Cache-Control" not in response.headers


@ENDS
def test_an_account_can_hold_a_listed_currency(
    client: TestClient, alice: dict[str, str], position: int
) -> None:
    code = listed(client, CURRENCY_LIST, alice)[position]["code"]

    response = client.post(
        "/api/v1/accounts",
        json={
            "kind": "wallet",
            "label": "Wallet",
            "tracking_mode": "ledger",
            "currencies": [code],
        },
        headers=alice,
    )

    assert response.status_code == 201, response.text
    assert response.json()["currencies"] == [code]


@ENDS
def test_an_institution_can_be_in_a_listed_country(
    client: TestClient, alice: dict[str, str], position: int
) -> None:
    code = listed(client, COUNTRY_LIST, alice)[position]["code"]

    response = client.post(
        "/api/v1/institutions",
        json={"name": "Bank A", "type": "bank", "country": code},
        headers=alice,
    )

    assert response.status_code == 201, response.text
    assert response.json()["country"] == code

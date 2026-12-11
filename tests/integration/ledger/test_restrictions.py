"""Units blocked and released at an account (docs/accounting.md#operation-variants)."""

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from conftest import IdentityProvider

OPERATIONS = "/api/v1/operations"
ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
DAY = "2026-11-02"
NEXT_DAY = "2026-11-03"

type Json = dict[str, Any]


@dataclass(frozen=True, slots=True)
class Holding:
    """Ten coins in a wallet since DAY."""

    headers: dict[str, str]
    wallet: str
    coin: str

    def restriction(self, kind: str, quantity: str, on: str, **changes: object) -> Json:
        return {
            "type": kind,
            "account_id": self.wallet,
            "asset_id": self.coin,
            "quantity": quantity,
            "on": on,
            "evidence": "Wallet statement: coins pledged",
            **changes,
        }

    def post(self, client: TestClient, body: Json) -> httpx2.Response:
        return client.post(OPERATIONS, json=body, headers=self.headers)


def created_id(response: httpx2.Response) -> str:
    assert response.status_code == 201, response.text
    id_: str = response.json()["id"]
    return id_


@pytest.fixture
def held(client: TestClient, identity_provider: IdentityProvider) -> Holding:
    headers = identity_provider.bearer("alice")
    account = {"kind": "wallet", "label": "Wallet", "tracking_mode": "ledger"}
    wallet = created_id(client.post(ACCOUNTS, json=account, headers=headers))
    asset = {"class": "crypto", "name": "Coin C"}
    coin = created_id(client.post(ASSETS, json=asset, headers=headers))
    funding = {
        "type": "cash_in",
        "account_id": wallet,
        "asset_id": coin,
        "quantity": "10",
        "booked_on": DAY,
    }
    created_id(client.post(OPERATIONS, json=funding, headers=headers))
    return Holding(headers, wallet, coin)


def shortfall(response: httpx2.Response) -> tuple[str, str, Decimal]:
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["reason"] == "insufficient_quantity"
    found = error["shortfall"]
    return found["bucket"], found["on"], Decimal(found["quantity"])


def test_a_release_moves_blocked_units_back_to_available(
    client: TestClient, held: Holding
) -> None:
    created_id(held.post(client, held.restriction("restrict", "4", DAY)))

    released = held.post(client, held.restriction("release", "3", NEXT_DAY))

    assert released.status_code == 201, released.text
    assert [
        (leg["role"], leg["bucket"], Decimal(leg["quantity"]), leg["effective_on"])
        for leg in released.json()["movements"]
    ] == [
        ("release", "blocked", Decimal(-3), NEXT_DAY),
        ("release", "available", Decimal(3), NEXT_DAY),
    ]


def test_restricting_more_than_is_available_is_refused(
    client: TestClient, held: Holding
) -> None:
    created_id(held.post(client, held.restriction("restrict", "6", DAY)))

    refused = held.post(client, held.restriction("restrict", "5", NEXT_DAY))

    assert shortfall(refused) == ("available", NEXT_DAY, Decimal(1))


def test_releasing_more_than_is_blocked_is_refused(
    client: TestClient, held: Holding
) -> None:
    created_id(held.post(client, held.restriction("restrict", "2", NEXT_DAY)))

    too_many = held.post(client, held.restriction("release", "3", NEXT_DAY))
    too_early = held.post(client, held.restriction("release", "2", DAY))

    assert shortfall(too_many) == ("blocked", NEXT_DAY, Decimal(1))
    assert shortfall(too_early) == ("blocked", DAY, Decimal(2))


def test_blocked_units_cannot_be_moved_out(client: TestClient, held: Holding) -> None:
    created_id(held.post(client, held.restriction("restrict", "8", DAY)))
    withdrawal = {
        "type": "cash_out",
        "account_id": held.wallet,
        "asset_id": held.coin,
        "quantity": "5",
        "booked_on": NEXT_DAY,
    }

    refused = held.post(client, withdrawal)

    assert shortfall(refused) == ("available", NEXT_DAY, Decimal(3))


@pytest.mark.parametrize(
    ("evidence", "reason"),
    [(None, "missing"), ("", "string_too_short")],
    ids=["missing", "empty"],
)
def test_a_restriction_states_its_evidence(
    client: TestClient, held: Holding, evidence: str | None, reason: str
) -> None:
    body = held.restriction("restrict", "2", DAY, evidence=evidence)
    if evidence is None:
        del body["evidence"]

    refused = held.post(client, body)

    assert refused.status_code == 422, refused.text
    assert refused.json()["error"]["fields"] == [{"path": "evidence", "reason": reason}]


def test_an_account_that_may_overdraw_its_fiat_never_releases_more_than_is_blocked(
    client: TestClient, held: Holding
) -> None:
    """``allow_negative`` lets only the available fiat go below zero."""
    account = {
        "kind": "bank",
        "label": "Overdraft",
        "tracking_mode": "ledger",
        "institution_id": created_id(
            client.post(
                "/api/v1/institutions",
                json={"name": "Bank A", "type": "bank", "country": "GE"},
                headers=held.headers,
            )
        ),
        "currencies": ["GEL"],
        "allow_negative": True,
    }
    overdraft = created_id(client.post(ACCOUNTS, json=account, headers=held.headers))
    found = client.get(ASSETS, params={"identifier": "GEL"}, headers=held.headers)
    lari = Holding(held.headers, overdraft, found.json()[0]["id"])

    restricted = lari.post(client, lari.restriction("restrict", "50", DAY))
    released = lari.post(client, lari.restriction("release", "80", NEXT_DAY))

    assert restricted.status_code == 201, restricted.text
    assert shortfall(released) == ("blocked", NEXT_DAY, Decimal(30))

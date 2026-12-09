"""A04 (spec §8): a crypto transfer with a network fee, then a rename.

Wallet A gets its 1 ETH from a ``cash_in`` on its opening day, because openings
are recorded from step 2.8 on.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

import httpx2
import pytest
from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from conftest import IdentityProvider

ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
OPERATIONS = "/api/v1/operations"
POSITIONS = "/api/v1/positions"
OPENED_ON = "2026-11-02"
SENT_ON = "2026-11-03"


def created(response: httpx2.Response) -> dict[str, object]:
    assert response.status_code == 201, response.text
    body: dict[str, object] = response.json()
    return body


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


def wallet(label: str) -> dict[str, str]:
    return {
        "kind": "wallet",
        "label": label,
        "tracking_mode": "ledger",
        "opened_on": OPENED_ON,
    }


@dataclass(frozen=True, slots=True)
class Scenario:
    wallet_a: dict[str, object]
    wallet_b: dict[str, object]
    eth: str
    transfer: dict[str, object]


@pytest.fixture
def scenario(client: TestClient, alice: dict[str, str]) -> Scenario:
    wallet_a = created(client.post(ACCOUNTS, json=wallet("Wallet A"), headers=alice))
    wallet_b = created(client.post(ACCOUNTS, json=wallet("Wallet B"), headers=alice))
    ether = {"class": "crypto", "name": "Ether"}
    eth = str(created(client.post(ASSETS, json=ether, headers=alice))["id"])
    funding = {
        "type": "cash_in",
        "account_id": wallet_a["id"],
        "asset_id": eth,
        "quantity": "1",
        "booked_on": OPENED_ON,
    }
    created(client.post(OPERATIONS, json=funding, headers=alice))
    transfer = {
        "type": "transfer",
        "from_account_id": wallet_a["id"],
        "to_account_id": wallet_b["id"],
        "asset_id": eth,
        "quantity": "0.400",
        "sent_on": SENT_ON,
        "received_on": SENT_ON,
        "fees": [{"account_id": wallet_a["id"], "asset_id": eth, "quantity": "0.005"}],
    }
    posted = created(client.post(OPERATIONS, json=transfer, headers=alice))
    return Scenario(wallet_a, wallet_b, eth, posted)


def holdings(client: TestClient, alice: dict[str, str], eth: str) -> dict[str, Decimal]:
    response = client.get(
        POSITIONS, params={"as_of": SENT_ON, "asset_id": eth}, headers=alice
    )
    assert response.status_code == 200, response.text
    return {
        position["holder"]["account_id"]: Decimal(position["quantity"])
        for position in response.json()["positions"]
    }


def test_a_keeps_0_595_eth_and_b_receives_0_400_of_a_0_995_total(
    client: TestClient, alice: dict[str, str], scenario: Scenario
) -> None:
    held = holdings(client, alice, scenario.eth)

    assert held == {
        scenario.wallet_a["id"]: Decimal("0.595"),
        scenario.wallet_b["id"]: Decimal("0.400"),
    }
    assert sum(held.values()) == Decimal("0.995")


def test_the_transfer_and_its_fee_are_traced_from_wallet_b(
    client: TestClient, alice: dict[str, str], scenario: Scenario
) -> None:
    listed = client.get(
        OPERATIONS, params={"account_id": str(scenario.wallet_b["id"])}, headers=alice
    )

    assert listed.json()["items"] == [scenario.transfer]
    legs = [
        (leg["role"], leg["holder"]["account_id"], Decimal(leg["quantity"]))
        for leg in listed.json()["items"][0]["movements"]
    ]
    assert legs == [
        ("transfer_out", scenario.wallet_a["id"], Decimal("-0.400")),
        ("transfer_in", scenario.wallet_b["id"], Decimal("0.400")),
        ("fee", scenario.wallet_a["id"], Decimal("-0.005")),
    ]


def test_wallet_b_keeps_its_id_and_history_after_the_rename(
    client: TestClient, alice: dict[str, str], scenario: Scenario
) -> None:
    wallet_b = scenario.wallet_b

    renamed = client.patch(
        f"{ACCOUNTS}/{wallet_b['id']}", json={"label": "Cold wallet"}, headers=alice
    )

    assert renamed.status_code == 200
    assert renamed.json() == {**wallet_b, "label": "Cold wallet"}
    assert client.get(f"{ACCOUNTS}/{wallet_b['id']}", headers=alice).json() == (
        renamed.json()
    )
    assert client.get(ACCOUNTS, headers=alice).json() == [
        scenario.wallet_a,
        renamed.json(),
    ]
    listed = client.get(
        OPERATIONS, params={"account_id": str(wallet_b["id"])}, headers=alice
    )
    assert listed.json()["items"] == [scenario.transfer]
    assert holdings(client, alice, scenario.eth)[str(wallet_b["id"])] == Decimal(
        "0.400"
    )

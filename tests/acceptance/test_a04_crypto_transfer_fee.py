"""A04, a crypto transfer with a fee, then a rename (spec §8).

Wallet A holds 1 ETH. It sends 0.400 ETH to wallet B and pays a 0.005 ETH network
fee. Then B is renamed, and keeps its ID and its history.

Covered so far: the rename (step 1.6). Not covered yet: the transfer, the fee and
the balances of A and B (step 2.4).
"""

from typing import TYPE_CHECKING

import httpx2
import pytest
from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from conftest import IdentityProvider

ACCOUNTS = "/api/v1/accounts"


def created(response: httpx2.Response) -> dict[str, object]:
    assert response.status_code == 201, response.text
    body: dict[str, object] = response.json()
    return body


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


def wallet(label: str) -> dict[str, str]:
    """A self-custody wallet, which has no institution."""
    return {"kind": "wallet", "label": label, "tracking_mode": "ledger"}


def test_wallet_b_keeps_its_id_after_the_rename(
    client: TestClient, alice: dict[str, str]
) -> None:
    wallet_a = created(client.post(ACCOUNTS, json=wallet("Wallet A"), headers=alice))
    wallet_b = created(client.post(ACCOUNTS, json=wallet("Wallet B"), headers=alice))

    renamed = client.patch(
        f"{ACCOUNTS}/{wallet_b['id']}", json={"label": "Cold wallet"}, headers=alice
    )

    assert renamed.status_code == 200
    assert renamed.json() == {**wallet_b, "label": "Cold wallet"}
    assert client.get(f"{ACCOUNTS}/{wallet_b['id']}", headers=alice).json() == (
        renamed.json()
    )
    assert client.get(ACCOUNTS, headers=alice).json() == [wallet_a, renamed.json()]

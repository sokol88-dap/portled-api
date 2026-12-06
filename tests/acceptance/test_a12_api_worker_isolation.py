"""A12, isolation through the API and the worker (spec §8).

Alice and Boris each keep a catalog of their own. Boris can't read, change or
refer to Alice's records, and gets the ``404`` that a record that doesn't exist
gets. Each list holds only its caller's records, and an owner named in a request
is refused.

Covered so far: institutions, accounts with their deposit terms, and assets. Not covered yet: the ledger
(step 2.11), files (step 3.1) and imports (steps 3.7 and 3.9).
"""

from typing import TYPE_CHECKING

import httpx2
import pytest
from fastapi.testclient import TestClient

from src.common.ids import new_id

if TYPE_CHECKING:
    from conftest import IdentityProvider

INSTITUTIONS = "/api/v1/institutions"
ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
BANK_A = {"name": "Bank A", "type": "bank", "country": "GE"}
DEPOSIT = {"kind": "term_deposit", "label": "Deposit", "tracking_mode": "ledger"}
PENSION = {"kind": "pension", "label": "Pension", "tracking_mode": "snapshot"}
TERMS = {"effective_on": "2026-10-02", "rate": "4.00", "rate_unit": "percent_per_year"}
# A synthetic ISIN with a valid check digit.
SHARE = {
    "class": "security",
    "name": "Share S",
    "identifiers": [{"scheme": "isin", "value": "XS0000000017"}],
}


def created(response: httpx2.Response) -> dict[str, object]:
    assert response.status_code == 201, response.text
    body: dict[str, object] = response.json()
    return body


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def boris(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("boris")


@pytest.fixture
def alices_bank(client: TestClient, alice: dict[str, str]) -> dict[str, object]:
    return created(client.post(INSTITUTIONS, json=BANK_A, headers=alice))


@pytest.fixture
def alices_deposit(
    client: TestClient, alice: dict[str, str], alices_bank: dict[str, object]
) -> dict[str, object]:
    body = {**DEPOSIT, "institution_id": alices_bank["id"], "currencies": ["GEL"]}
    return created(client.post(ACCOUNTS, json=body, headers=alice))


@pytest.fixture
def alices_share(client: TestClient, alice: dict[str, str]) -> dict[str, object]:
    return created(client.post(ASSETS, json=SHARE, headers=alice))


@pytest.mark.parametrize(
    ("method", "collection", "change"),
    [
        ("GET", INSTITUTIONS, None),
        ("PATCH", INSTITUTIONS, {"name": "Bank B"}),
        ("GET", ACCOUNTS, None),
        ("PATCH", ACCOUNTS, {"label": "Mine now"}),
        ("PATCH", ACCOUNTS, {"closed_on": "2026-11-30"}),
        ("PATCH", ACCOUNTS, {"terms": TERMS}),
        ("GET", ASSETS, None),
        ("PATCH", ASSETS, {"name": "Mine now"}),
        ("PATCH", ASSETS, {"identifiers": []}),
    ],
    ids=[
        "get-institution",
        "rename-institution",
        "get-account",
        "rename",
        "close",
        "add-terms",
        "get-asset",
        "rename-asset",
        "clear-identifiers",
    ],
)
def test_boris_gets_for_alices_record_the_404_of_a_record_that_does_not_exist(
    client: TestClient,
    alice: dict[str, str],
    boris: dict[str, str],
    alices_bank: dict[str, object],
    alices_deposit: dict[str, object],
    alices_share: dict[str, object],
    method: str,
    collection: str,
    change: dict[str, object] | None,
) -> None:
    alices = {
        INSTITUTIONS: alices_bank,
        ACCOUNTS: alices_deposit,
        ASSETS: alices_share,
    }[collection]

    foreign = client.request(
        method, f"{collection}/{alices['id']}", json=change, headers=boris
    )
    missing = client.request(
        method, f"{collection}/{new_id()}", json=change, headers=boris
    )

    assert foreign.status_code == 404
    assert foreign.json() == missing.json()
    assert client.get(f"{collection}/{alices['id']}", headers=alice).json() == alices


def test_boris_cannot_open_an_account_at_alices_institution(
    client: TestClient, boris: dict[str, str], alices_bank: dict[str, object]
) -> None:
    body = {**DEPOSIT, "institution_id": alices_bank["id"]}

    response = client.post(ACCOUNTS, json=body, headers=boris)

    assert response.status_code == 404
    assert client.get(ACCOUNTS, headers=boris).json() == []


def test_boris_cannot_move_his_account_to_alices_institution(
    client: TestClient, boris: dict[str, str], alices_bank: dict[str, object]
) -> None:
    boriss = created(client.post(ACCOUNTS, json=PENSION, headers=boris))

    response = client.patch(
        f"{ACCOUNTS}/{boriss['id']}",
        json={"institution_id": alices_bank["id"]},
        headers=boris,
    )

    assert response.status_code == 404
    assert client.get(f"{ACCOUNTS}/{boriss['id']}", headers=boris).json() == boriss


def test_each_list_holds_only_its_callers_records(
    client: TestClient,
    alice: dict[str, str],
    boris: dict[str, str],
    alices_bank: dict[str, object],
    alices_deposit: dict[str, object],
    alices_share: dict[str, object],
) -> None:
    boriss_bank = created(client.post(INSTITUTIONS, json=BANK_A, headers=boris))
    boriss_pension = created(client.post(ACCOUNTS, json=PENSION, headers=boris))
    boriss_share = created(client.post(ASSETS, json=SHARE, headers=boris))
    # Alice's deposit holds GEL, so she has its fiat asset. Boris has none.
    alices_lari = client.get(ASSETS, params={"class": "fiat"}, headers=alice).json()

    lists = {
        owner: (
            client.get(INSTITUTIONS, headers=headers).json(),
            client.get(ACCOUNTS, headers=headers).json(),
            client.get(ASSETS, headers=headers).json(),
        )
        for owner, headers in (("alice", alice), ("boris", boris))
    }

    assert [asset["fiat_code"] for asset in alices_lari] == ["GEL"]
    assert lists == {
        "alice": ([alices_bank], [alices_deposit], [*alices_lari, alices_share]),
        "boris": ([boriss_bank], [boriss_pension], [boriss_share]),
    }


def test_an_identifier_of_alices_never_conflicts_with_boriss(
    client: TestClient,
    alice: dict[str, str],
    boris: dict[str, str],
    alices_share: dict[str, object],
) -> None:
    """Identifiers are unique per owner. A 409 would also give Boris the ID of
    Alice's asset."""
    boriss_share = created(client.post(ASSETS, json=SHARE, headers=boris))

    found = client.get(
        ASSETS, params={"identifier": "XS0000000017"}, headers=boris
    ).json()

    assert boriss_share["id"] != alices_share["id"]
    assert found == [boriss_share]
    assert client.get(ASSETS, headers=alice).json() == [alices_share]


def test_the_same_name_in_two_catalogs_makes_two_independent_records(
    client: TestClient,
    alice: dict[str, str],
    boris: dict[str, str],
    alices_bank: dict[str, object],
) -> None:
    boriss_bank = created(client.post(INSTITUTIONS, json=BANK_A, headers=boris))

    client.patch(
        f"{INSTITUTIONS}/{boriss_bank['id']}", json={"country": "CA"}, headers=boris
    )

    assert boriss_bank["id"] != alices_bank["id"]
    assert client.get(f"{INSTITUTIONS}/{alices_bank['id']}", headers=alice).json() == (
        alices_bank
    )


@pytest.fixture
def alice_id(client: TestClient, alice: dict[str, str]) -> str:
    owner_id: str = client.get("/api/v1/auth/me", headers=alice).json()["id"]
    return owner_id


def refused_owner_override(response: httpx2.Response) -> bool:
    return response.status_code == 422 and response.json()["error"]["fields"] == [
        {"path": "owner_id", "reason": "owner_override_forbidden"}
    ]


@pytest.mark.parametrize("path", [INSTITUTIONS, ACCOUNTS, ASSETS])
def test_boris_cannot_list_alices_records_by_naming_her(
    client: TestClient,
    alices_deposit: dict[str, object],
    alices_share: dict[str, object],
    boris: dict[str, str],
    alice_id: str,
    path: str,
) -> None:
    response = client.get(path, params={"owner_id": alice_id}, headers=boris)

    assert refused_owner_override(response)


@pytest.mark.parametrize(
    ("path", "body"),
    [(INSTITUTIONS, BANK_A), (ACCOUNTS, PENSION), (ASSETS, SHARE)],
    ids=["institution", "account", "asset"],
)
def test_boris_cannot_add_a_record_to_alices_catalog_by_naming_her(
    client: TestClient,
    alice: dict[str, str],
    boris: dict[str, str],
    alice_id: str,
    path: str,
    body: dict[str, object],
) -> None:
    response = client.post(path, json={**body, "owner_id": alice_id}, headers=boris)

    assert refused_owner_override(response)
    assert client.get(path, headers=alice).json() == []
    assert client.get(path, headers=boris).json() == []

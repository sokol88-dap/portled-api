"""``Idempotency-Key`` on ``POST /operations`` (docs/api.md#idempotency)."""

from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from conftest import IdentityProvider

OPERATIONS = "/api/v1/operations"
ACCOUNTS = "/api/v1/accounts"
REPLAYED = "Idempotent-Replayed"
DAY = "2026-11-02"

type Json = dict[str, Any]


def open_bank(client: TestClient, headers: dict[str, str]) -> str:
    """A GEL account with nothing in it."""
    body = {
        "kind": "wallet",
        "label": "Current",
        "tracking_mode": "ledger",
        "currencies": ["GEL"],
    }
    response = client.post(ACCOUNTS, json=body, headers=headers)
    assert response.status_code == 201, response.text
    account_id: str = response.json()["id"]
    return account_id


def cash(kind: str, account_id: str, quantity: str) -> Json:
    return {
        "type": kind,
        "account_id": account_id,
        "currency": "GEL",
        "quantity": quantity,
        "booked_on": DAY,
    }


def keyed(headers: dict[str, str], key: str) -> dict[str, str]:
    return {**headers, "Idempotency-Key": key}


def operations_at(
    client: TestClient, headers: dict[str, str], account_id: str
) -> list[Json]:
    found = client.get(OPERATIONS, params={"account_id": account_id}, headers=headers)
    items: list[Json] = found.json()["items"]
    return items


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


def test_a_retry_with_the_same_key_replays_the_first_response(
    client: TestClient, alice: dict[str, str]
) -> None:
    bank = open_bank(client, alice)
    deposit = cash("cash_in", bank, "100")
    first = client.post(OPERATIONS, json=deposit, headers=keyed(alice, "deposit-1"))

    retry = client.post(OPERATIONS, json=deposit, headers=keyed(alice, "deposit-1"))

    assert (retry.status_code, retry.json()) == (201, first.json())
    assert (first.headers.get(REPLAYED), retry.headers.get(REPLAYED)) == (None, "true")
    assert len(operations_at(client, alice, bank)) == 1


def test_a_key_whose_command_was_refused_is_free_for_a_retry(
    client: TestClient, alice: dict[str, str]
) -> None:
    bank = open_bank(client, alice)
    withdrawal = cash("cash_out", bank, "30")
    refused = client.post(OPERATIONS, json=withdrawal, headers=keyed(alice, "out-1"))
    client.post(OPERATIONS, json=cash("cash_in", bank, "100"), headers=alice)

    retry = client.post(OPERATIONS, json=withdrawal, headers=keyed(alice, "out-1"))

    assert refused.status_code == 409, refused.text
    assert retry.status_code == 201, retry.text
    assert REPLAYED not in retry.headers
    assert len(operations_at(client, alice, bank)) == 2


def test_two_owners_use_one_key_without_affecting_each_other(
    client: TestClient, identity_provider: IdentityProvider
) -> None:
    owners = [identity_provider.bearer("alice"), identity_provider.bearer("boris")]
    deposits = [cash("cash_in", open_bank(client, owner), "100") for owner in owners]

    alices, boriss, alices_retry = (
        client.post(OPERATIONS, json=deposit, headers=keyed(owner, "same"))
        for owner, deposit in zip(
            [*owners, owners[0]], [*deposits, deposits[0]], strict=True
        )
    )

    assert (alices.status_code, boriss.status_code) == (201, 201)
    assert REPLAYED not in boriss.headers
    assert alices_retry.headers.get(REPLAYED) == "true"


@pytest.mark.parametrize(
    ("key", "reason"),
    [
        ("", "string_too_short"),
        ("k" * 256, "string_too_long"),
        ("tab\there", "string_pattern_mismatch"),
    ],
    ids=["empty", "too-long", "control-character"],
)
def test_a_key_that_is_not_1_to_255_printable_ascii_characters_is_refused(
    client: TestClient, alice: dict[str, str], key: str, reason: str
) -> None:
    bank = open_bank(client, alice)

    response = client.post(
        OPERATIONS, json=cash("cash_in", bank, "100"), headers=keyed(alice, key)
    )

    assert response.status_code == 422, response.text
    assert response.json()["error"]["fields"] == [
        {"path": "Idempotency-Key", "reason": reason}
    ]
    assert operations_at(client, alice, bank) == []

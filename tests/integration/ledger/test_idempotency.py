"""``Idempotency-Key`` on ``POST /operations`` (docs/api.md#idempotency)."""

from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from pydantic import TypeAdapter
from sqlalchemy import insert

from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork
from src.ledger import schemas, service
from src.ledger.tables import idempotency_keys

if TYPE_CHECKING:
    from conftest import IdentityProvider, MakeUser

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


ACCOUNT = "0193a6c1-0000-7000-8000-00000000000b"
USD = "0193a6c1-0000-7000-8000-0000000000a1"
GEL = "0193a6c1-0000-7000-8000-0000000000a2"
EXCHANGE: Json = {
    "type": "fx",
    "debit": {
        "account_id": ACCOUNT,
        "asset_id": USD,
        "amount": "1000",
        "booked_on": DAY,
    },
    "credit": {
        "account_id": ACCOUNT,
        "asset_id": GEL,
        "amount": "2700",
        "booked_on": DAY,
    },
    "fees": [{"account_id": ACCOUNT, "asset_id": USD, "quantity": "1.50"}],
}
INTEREST: Json = {
    "type": "interest",
    "account_id": ACCOUNT,
    "asset_id": GEL,
    "net_amount": "18",
    "booked_on": DAY,
    "components": {
        "gross": {"asset_id": GEL, "amount": "20"},
        "withholding": [{"asset_id": GEL, "amount": "2"}],
    },
}
FEE: Json = {
    "type": "fee",
    "account_id": ACCOUNT,
    "asset_id": USD,
    "amount": "1.50",
    "booked_on": DAY,
}
# The fingerprints that the API gave these bodies before step 5.5.1, and the one of a
# correction that replaces an operation with EXCHANGE. Never recompute them.
STORED_BEFORE = [
    (EXCHANGE, "88e686243ff12fa4d13e5d1d62de3afda36f8c50f7bebaa58a885de5ba576fcc"),
    (INTEREST, "cf0c19159a1c7ebda09ef47101477d86acfebeda68580cfe9905d90d35504505"),
    (FEE, "7485494128aa3e2c35a02cdaf47191e281623c820d2a2e261eea48249892db70"),
]
CORRECTION_STORED_BEFORE = (
    "12e564010d337deefc5b04ec6a843a12a66cf328d6e8dba1c5785f954e2f96c4"
)
FIRST_REPLY: dict[str, object] = {"id": "the reply of the first request"}


async def store_key(
    uow: UnitOfWork, owner: OwnerId, path: str, fingerprint: str
) -> None:
    """A key as an API from before step 5.5.1 left it."""
    async with uow.owner_transaction(owner) as session:
        await session.execute(
            insert(idempotency_keys).values(
                owner_id=owner,
                id=new_id(),
                method="POST",
                resource=f"POST {path}",
                key="stored-before",
                fingerprint=bytes.fromhex(fingerprint),
                status_code=201,
                response=FIRST_REPLY,
            )
        )


@pytest.mark.parametrize(
    ("body", "fingerprint"), STORED_BEFORE, ids=["fx", "interest", "fee"]
)
async def test_a_key_stored_before_currencies_replays_its_operation(
    api_uow: UnitOfWork, make_user: MakeUser, body: Json, fingerprint: str
) -> None:
    owner = await make_user("alice")
    await store_key(api_uow, owner, "/operations", fingerprint)
    request: schemas.OperationRequest = TypeAdapter(
        schemas.OperationRequest
    ).validate_python(body)

    reply = await service.create_operation(api_uow, owner, request, "stored-before")

    assert (reply.replayed, reply.body) == (True, FIRST_REPLY)


async def test_a_key_stored_before_currencies_replays_its_correction(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    owner = await make_user("alice")
    operation = new_id()
    path = f"/operations/{operation}/corrections"
    await store_key(api_uow, owner, path, CORRECTION_STORED_BEFORE)
    request = schemas.CorrectionRequest.model_validate(
        {"expected_revision": 1, "reason": "Wrong amount", "replace": EXCHANGE}
    )

    reply = await service.correct_operation(
        api_uow, owner, operation, request, "stored-before"
    )

    assert (reply.replayed, reply.body) == (True, FIRST_REPLY)


def test_a_key_sent_with_an_asset_and_then_its_currency_is_reused(
    client: TestClient, alice: dict[str, str]
) -> None:
    """Two ways to say one thing are two bodies (ADR-0028)."""
    income = {
        "type": "interest",
        "account_id": open_bank(client, alice),
        "net_amount": "20",
        "booked_on": DAY,
    }
    by_currency = {**income, "currency": "GEL"}
    first = client.post(OPERATIONS, json=by_currency, headers=keyed(alice, "interest"))
    by_asset = {**income, "asset_id": first.json()["movements"][0]["asset_id"]}

    retry = client.post(OPERATIONS, json=by_currency, headers=keyed(alice, "interest"))
    reused = client.post(OPERATIONS, json=by_asset, headers=keyed(alice, "interest"))

    assert (first.status_code, retry.headers.get(REPLAYED)) == (201, "true")
    assert reused.status_code == 409, reused.text
    assert reused.json()["error"]["reason"] == "idempotency_key_reused"

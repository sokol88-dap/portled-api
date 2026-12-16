"""A10 (spec §8): corrections and recovery, the correction part.

A historical debit at Bank A is corrected and a fee is voided, each with its
reason. The originals stay traceable, the balances are restated, and a retry on
the stale revision gets ``409``. The extraction part, an extractor stopped after a
chunk and started again, comes with step 3.5.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from conftest import IdentityProvider

INSTITUTIONS = "/api/v1/institutions"
ACCOUNTS = "/api/v1/accounts"
OPERATIONS = "/api/v1/operations"
POSITIONS = "/api/v1/positions"
OPENED_ON = "2026-09-01"
END_OF_SEPTEMBER = "2026-09-30"
END_OF_OCTOBER = "2026-10-31"
CORRECTED = "The statement shows 250 GEL for the rent."
VOIDED = "The fee was entered twice."

type Json = dict[str, Any]


def created(response: httpx2.Response) -> Json:
    assert response.status_code == 201, response.text
    body: Json = response.json()
    return body


@dataclass(frozen=True, slots=True)
class BankA:
    """Alice's account at Bank A, with a month of history in lari."""

    client: TestClient
    headers: dict[str, str]
    account_id: str
    rent: Json
    fee: Json

    def lari(self, kind: str, quantity: str, booked_on: str) -> Json:
        return {
            "type": kind,
            "account_id": self.account_id,
            "currency": "GEL",
            "quantity": quantity,
            "booked_on": booked_on,
        }

    def correct(self, operation_id: str, body: Json) -> httpx2.Response:
        return self.client.post(
            f"{OPERATIONS}/{operation_id}/corrections", json=body, headers=self.headers
        )

    def operation(self, operation_id: str) -> Json:
        response = self.client.get(f"{OPERATIONS}/{operation_id}", headers=self.headers)
        assert response.status_code == 200, response.text
        body: Json = response.json()
        return body

    def balance(self, as_of: str) -> Decimal:
        response = self.client.get(
            POSITIONS,
            params={"as_of": as_of, "account_id": self.account_id},
            headers=self.headers,
        )
        assert response.status_code == 200, response.text
        [position] = response.json()["positions"]
        return Decimal(position["quantity"])


@pytest.fixture
def bank_a(client: TestClient, identity_provider: IdentityProvider) -> BankA:
    headers = identity_provider.bearer("alice")

    def post(path: str, body: Json) -> Json:
        return created(client.post(path, json=body, headers=headers))

    bank = post(INSTITUTIONS, {"name": "Bank A", "type": "bank", "country": "GE"})
    account_id: str = post(
        ACCOUNTS,
        {
            "kind": "bank",
            "label": "Bank A",
            "tracking_mode": "ledger",
            "institution_id": bank["id"],
            "opened_on": OPENED_ON,
        },
    )["id"]
    history = BankA(client, headers, account_id, {}, {})
    salary = post(OPERATIONS, history.lari("cash_in", "1000", OPENED_ON))
    rent = post(OPERATIONS, history.lari("cash_out", "200", "2026-09-10"))
    fee = post(
        OPERATIONS,
        {
            "type": "fee",
            "account_id": account_id,
            "asset_id": salary["movements"][0]["asset_id"],
            "amount": "5",
            "booked_on": "2026-09-15",
        },
    )
    post(OPERATIONS, history.lari("cash_out", "100", "2026-10-01"))
    return BankA(client, headers, account_id, rent, fee)


def test_a_corrected_debit_keeps_its_original_and_restates_the_balance(
    bank_a: BankA,
) -> None:
    corrected = created(
        bank_a.correct(
            bank_a.rent["id"],
            {
                "expected_revision": 1,
                "reason": CORRECTED,
                "replace": bank_a.lari("cash_out", "250", "2026-09-10"),
            },
        )
    )

    original, replacement = bank_a.operation(bank_a.rent["id"])["revisions"]
    assert (original["kind"], original["payload"]["quantity"]) == ("original", "200")
    assert (replacement["kind"], replacement["reason"]) == ("replace", CORRECTED)
    [change] = corrected["balances"]
    assert Decimal(change["before"]["quantity"]) == Decimal(695)
    assert Decimal(change["after"]["quantity"]) == Decimal(645)
    assert bank_a.balance(END_OF_SEPTEMBER) == Decimal(745)
    assert bank_a.balance(END_OF_OCTOBER) == Decimal(645)


def test_a_voided_fee_keeps_its_original_and_restates_the_balance(
    bank_a: BankA,
) -> None:
    created(
        bank_a.correct(
            bank_a.fee["id"], {"expected_revision": 1, "reason": VOIDED, "void": True}
        )
    )

    voided = bank_a.operation(bank_a.fee["id"])
    assert (voided["status"], voided["movements"]) == ("voided", [])
    original, void = voided["revisions"]
    assert (original["kind"], original["payload"]["amount"]) == ("original", "5")
    assert (void["kind"], void["reason"]) == ("void", VOIDED)
    assert bank_a.balance(END_OF_SEPTEMBER) == Decimal(800)


def test_a_retry_on_the_stale_revision_gets_409_and_changes_nothing(
    bank_a: BankA,
) -> None:
    correction = {
        "expected_revision": 1,
        "reason": CORRECTED,
        "replace": bank_a.lari("cash_out", "250", "2026-09-10"),
    }
    created(bank_a.correct(bank_a.rent["id"], correction))
    before = bank_a.operation(bank_a.rent["id"])

    retried = bank_a.correct(bank_a.rent["id"], correction)

    assert retried.status_code == 409, retried.text
    error = retried.json()["error"]
    assert (error["reason"], error["current_revision"]) == ("stale_revision", 2)
    assert bank_a.operation(bank_a.rent["id"]) == before
    assert bank_a.balance(END_OF_OCTOBER) == Decimal(645)

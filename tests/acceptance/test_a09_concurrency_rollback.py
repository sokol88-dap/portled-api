"""A09 (spec §8): concurrency and rollback, the ledger parts.

Each racer is a thread, and a barrier releases them together against
``live_server``. Each race runs 20 times, and the assertions are about the end state
only (docs/testing.md#concurrency-tests). The failure injected into an import commit
is added with the import commit, in stage 3.
"""

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING, Any

import httpx2
import pytest

if TYPE_CHECKING:
    from conftest import IdentityProvider

ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
OPERATIONS = "/api/v1/operations"
POSITIONS = "/api/v1/positions"
OPENED_ON = "2026-11-02"
BOOKED_ON = "2026-11-03"
REPLAYED = "Idempotent-Replayed"
RACES = 20

type Json = dict[str, Any]


def created(response: httpx2.Response) -> Json:
    assert response.status_code == 201, response.text
    body: Json = response.json()
    return body


@dataclass(frozen=True, slots=True)
class Wallet:
    """A wallet that holds 10 coins from the day it opens."""

    base_url: str
    headers: dict[str, str]
    account_id: str
    coin: str

    def cash_out(self, quantity: str) -> Json:
        return {
            "type": "cash_out",
            "account_id": self.account_id,
            "asset_id": self.coin,
            "quantity": quantity,
            "booked_on": BOOKED_ON,
        }

    def post(self, body: Json, key: str | None = None) -> httpx2.Response:
        keyed = {} if key is None else {"Idempotency-Key": key}
        return httpx2.post(
            f"{self.base_url}{OPERATIONS}", json=body, headers={**self.headers, **keyed}
        )

    def operations(self) -> list[Json]:
        response = httpx2.get(
            f"{self.base_url}{OPERATIONS}",
            params={"account_id": self.account_id},
            headers=self.headers,
        )
        assert response.status_code == 200, response.text
        found: list[Json] = response.json()["items"]
        return found

    def quantity(self) -> Decimal:
        response = httpx2.get(
            f"{self.base_url}{POSITIONS}",
            params={"account_id": self.account_id, "as_of": BOOKED_ON},
            headers=self.headers,
        )
        assert response.status_code == 200, response.text
        [position] = response.json()["positions"]
        return Decimal(position["quantity"])


@dataclass(frozen=True, slots=True)
class Owner:
    base_url: str
    headers: dict[str, str]
    coin: str

    def open_wallet(self) -> Wallet:
        body = {
            "kind": "wallet",
            "label": "Wallet A",
            "tracking_mode": "ledger",
            "opened_on": OPENED_ON,
        }
        account = created(
            httpx2.post(f"{self.base_url}{ACCOUNTS}", json=body, headers=self.headers)
        )
        wallet = Wallet(self.base_url, self.headers, account["id"], self.coin)
        funding = {**wallet.cash_out("10"), "type": "cash_in", "booked_on": OPENED_ON}
        created(wallet.post(funding))
        return wallet


@pytest.fixture
def alice(live_server: str, identity_provider: IdentityProvider) -> Owner:
    headers = identity_provider.bearer("alice")
    coin = {"class": "crypto", "name": "Coin C"}
    asset = created(httpx2.post(f"{live_server}{ASSETS}", json=coin, headers=headers))
    return Owner(live_server, headers, asset["id"])


def at_once(*requests: Callable[[], httpx2.Response]) -> list[httpx2.Response]:
    """Send each request from a thread of its own, all released together."""
    barrier = threading.Barrier(len(requests))

    def released(request: Callable[[], httpx2.Response]) -> httpx2.Response:
        barrier.wait()
        return request()

    with ThreadPoolExecutor(len(requests)) as racers:
        sent = [racers.submit(released, request) for request in requests]
        return [response.result() for response in sent]


def outcome(response: httpx2.Response) -> tuple[int, str]:
    reason = response.json()["error"]["reason"] if response.is_error else ""
    return response.status_code, reason


def test_the_same_key_and_payload_sent_at_once_post_one_operation(
    alice: Owner,
) -> None:
    for race in range(RACES):
        wallet = alice.open_wallet()
        body = wallet.cash_out("1")

        send = partial(wallet.post, body, key=f"race-{race}")

        first, second = at_once(send, send)

        assert (first.status_code, second.status_code) == (201, 201), f"race {race}"
        assert first.json() == second.json(), f"race {race}"
        replayed = [first.headers.get(REPLAYED), second.headers.get(REPLAYED)]
        assert sorted(replayed, key=str) == [None, "true"], f"race {race}"
        assert len(wallet.operations()) == 2, f"race {race}"
        assert wallet.quantity() == Decimal(9), f"race {race}"


def test_the_same_key_with_another_payload_is_refused(alice: Owner) -> None:
    wallet = alice.open_wallet()
    first = wallet.post(wallet.cash_out("1"), key="cash-out")

    changed = wallet.post(wallet.cash_out("2"), key="cash-out")

    assert first.status_code == 201, first.text
    assert outcome(changed) == (409, "idempotency_key_reused")
    assert len(wallet.operations()) == 2
    assert wallet.quantity() == Decimal(9)


def test_two_debits_that_together_exceed_the_balance_leave_it_correct(
    alice: Owner,
) -> None:
    for race in range(RACES):
        wallet = alice.open_wallet()
        send = partial(wallet.post, wallet.cash_out("6"))

        responses = at_once(send, send)

        assert sorted(map(outcome, responses)) == [
            (201, ""),
            (409, "insufficient_quantity"),
        ], f"race {race}"
        assert len(wallet.operations()) == 2, f"race {race}"
        assert wallet.quantity() == Decimal(4), f"race {race}"

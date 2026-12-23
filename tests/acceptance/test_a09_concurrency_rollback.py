"""A09 (spec §8): concurrency and rollback, of the ledger and of an import's commit.

Each racer is a thread, and a barrier releases them together against
``live_server``. Each race runs 20 times, and the assertions are about the end state
only (docs/testing.md#concurrency-tests). A failure is injected into a commit at each
of its postings (docs/testing.md#failure-injection).
"""

import threading
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Table, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from src.imports.tables import evidence_links
from src.ledger import posting_handler
from src.ledger.core.commands import Command
from src.ledger.tables import (
    idempotency_keys,
    movements,
    operation_revisions,
    operation_sources,
    operations,
)
from support.controlled_extractor import ControlledExtractor
from support.drafts import IMPORTS, extract, send_commit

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


# An import's commit.

INSTITUTIONS = "/api/v1/institutions"
ME = "/api/v1/auth/me"
# What a commit writes, apart from the import itself.
WRITTEN: tuple[Table, ...] = (
    operations,
    operation_revisions,
    movements,
    operation_sources,
    evidence_links,
    idempotency_keys,
)


@dataclass(frozen=True, slots=True)
class Importer:
    """An owner whose current and savings accounts the statement names."""

    client: httpx2.Client
    headers: dict[str, str]
    owner_id: OwnerId
    refs: Mapping[str, str]


def importer(client: httpx2.Client, headers: dict[str, str]) -> Importer:
    bank = created(
        client.post(
            INSTITUTIONS,
            json={"name": "Bank A", "type": "bank", "country": "GE"},
            headers=headers,
        )
    )
    body = {
        "kind": "bank",
        "tracking_mode": "ledger",
        "institution_id": bank["id"],
        "currencies": ["GEL"],
        "allow_negative": True,
    }
    refs = {
        ref: created(
            client.post(ACCOUNTS, json={**body, "label": ref}, headers=headers)
        )["id"]
        for ref in ("acc-4321", "acc-8765")
    }
    owner_id = OwnerId(UUID(client.get(ME, headers=headers).json()["id"]))
    return Importer(client, headers, owner_id, refs)


async def written(uow: UnitOfWork, owner: OwnerId) -> dict[str, int]:
    """How many rows the owner has in each table a commit writes."""
    async with uow.owner_transaction(owner) as session:
        return {
            table.name: (
                await session.execute(select(func.count()).select_from(table))
            ).scalar_one()
            for table in WRITTEN
        }


class InjectedFailure(Exception):
    """Partway through a commit."""


@pytest.mark.usefixtures("empty_queue")
@pytest.mark.parametrize("failing", [1, 2, 3])
async def test_a_failure_at_the_nth_posting_leaves_nothing_and_the_next_commit_succeeds(
    client: TestClient,
    identity_provider: IdentityProvider,
    api_uow: UnitOfWork,
    monkeypatch: pytest.MonkeyPatch,
    failing: int,
) -> None:
    owner = importer(client, identity_provider.bearer("alice"))
    extractor = ControlledExtractor(client, identity_provider.service_token())
    job = extract(client, extractor, owner.headers, "a08_statement", owner.refs)
    items_url = f"{IMPORTS}/{job}/items"
    first = client.get(items_url, headers=owner.headers).json()["items"][0]
    decided = client.patch(
        f"{items_url}/{first['id']}", json={"decision": "create"}, headers=owner.headers
    )
    assert decided.status_code == 200, decided.text
    before = client.get(items_url, headers=owner.headers).json()
    post_operation = posting_handler.post_operation
    calls = 0

    async def failing_at_the_nth(
        session: AsyncSession, owner_id: OwnerId, command: Command, **options: Any
    ) -> UUID:
        nonlocal calls
        calls += 1
        if calls == failing:
            raise InjectedFailure
        return await post_operation(session, owner_id, command, **options)

    with monkeypatch.context() as patched:
        patched.setattr(posting_handler, "post_operation", failing_at_the_nth)
        failed = send_commit(client, owner.headers, job, key="commit")

    assert outcome(failed) == (500, "internal_server_error")
    assert calls == failing
    assert await written(api_uow, owner.owner_id) == dict.fromkeys(
        (table.name for table in WRITTEN), 0
    )
    found = client.get(f"{IMPORTS}/{job}", headers=owner.headers).json()
    assert (found["stage"], found["revision"]) == ("review", 2)
    assert (found["committed_at"], found["commit_result"]) == (None, None)
    assert client.get(items_url, headers=owner.headers).json() == before

    retried = send_commit(client, owner.headers, job, key="commit")

    assert retried.status_code == 200, retried.text
    assert REPLAYED not in retried.headers
    assert (await written(api_uow, owner.owner_id))["operations"] == 3


@pytest.mark.usefixtures("empty_queue")
@pytest.mark.parametrize("same_key", [True, False], ids=["same-key", "two-keys"])
async def test_two_commits_of_one_import_at_once_post_it_once(
    live_server: str,
    identity_provider: IdentityProvider,
    api_uow: UnitOfWork,
    same_key: bool,
) -> None:
    with httpx2.Client(base_url=live_server) as http:
        owner = importer(http, identity_provider.bearer("alice"))
        extractor = ControlledExtractor(http, identity_provider.service_token())
        for race in range(RACES):
            job = extract(http, extractor, owner.headers, "a08_statement", owner.refs)
            before = await written(api_uow, owner.owner_id)
            keys = [f"race-{race}", f"race-{race}" if same_key else f"other-{race}"]

            responses = at_once(
                *(partial(send_commit, http, owner.headers, job, key) for key in keys)
            )

            after = await written(api_uow, owner.owner_id)
            # The first import creates. Every later one links the same records.
            posted = 3 if race == 0 else 0
            assert after["operations"] - before["operations"] == posted, f"race {race}"
            assert after["evidence_links"] - before["evidence_links"] == 8
            assert after["idempotency_keys"] - before["idempotency_keys"] == 1
            if same_key:
                replayed = [found.headers.get(REPLAYED) for found in responses]
                assert [found.status_code for found in responses] == [200, 200]
                assert sorted(replayed, key=str) == [None, "true"], f"race {race}"
                assert responses[0].json() == responses[1].json()
            else:
                assert sorted(map(outcome, responses)) == [
                    (200, ""),
                    (409, "import_already_committed"),
                ], f"race {race}"

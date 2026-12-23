"""Commits that race each other, and postings by hand, on the role engine.

Each racer is an asyncio task, and a barrier releases them together. Each race runs
20 times and checks only the end state (docs/testing.md#concurrency-tests). A
deadlock would fail a racer: PostgreSQL ends one of its two transactions.
"""

import asyncio
from collections.abc import Awaitable, Callable
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING, Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from pydantic import TypeAdapter
from sqlalchemy import func, select

from src.common.clock import FixedClock
from src.common.errors import UnresolvedItems
from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork
from src.imports import commit
from src.imports.schemas import CommitRequest
from src.ledger import schemas as ledger_schemas
from src.ledger import service as ledger
from src.ledger.idempotency import Reply
from src.ledger.tables import movements, operations
from support.controlled_extractor import ControlledExtractor
from support.drafts import import_items

if TYPE_CHECKING:
    from conftest import IdentityProvider

pytestmark = pytest.mark.usefixtures("empty_queue")

RACES = 20
OPERATIONS: TypeAdapter[ledger_schemas.OperationRequest] = TypeAdapter(
    ledger_schemas.OperationRequest
)

type Json = dict[str, Any]


class Bank:
    """An owner with two accounts that hold 10,000 GEL each."""

    def __init__(
        self, client: TestClient, headers: dict[str, str], extractor: str
    ) -> None:
        self.client = client
        self.headers = headers
        self.extractor = ControlledExtractor(client, extractor)
        self.owner = OwnerId(
            UUID(client.get("/api/v1/auth/me", headers=headers).json()["id"])
        )
        self.bank = self.created(
            "institutions", {"name": "Bank A", "type": "bank", "country": "GE"}
        )
        self.first, self.second = self.account(), self.account()

    def created(self, collection: str, body: Json) -> str:
        response = self.client.post(
            f"/api/v1/{collection}", json=body, headers=self.headers
        )
        assert response.status_code == 201, response.text
        record_id: str = response.json()["id"]
        return record_id

    def account(self) -> str:
        account = self.created(
            "accounts",
            {
                "kind": "bank",
                "label": f"Account {new_id()}",
                "tracking_mode": "ledger",
                "institution_id": self.bank,
                "opened_on": "2026-11-01",
            },
        )
        funding = {
            "type": "cash_in",
            "account_id": account,
            "currency": "GEL",
            "quantity": "10000",
            "booked_on": "2026-11-01",
        }
        self.created("operations", funding)
        return account

    def imports(self, *items: Json, content: bytes | None = None) -> UUID:
        accounts = {"first": self.first, "second": self.second}
        return UUID(
            import_items(
                self.client, self.extractor, self.headers, accounts, items, content
            )
        )


@pytest.fixture
def alice(client: TestClient, identity_provider: IdentityProvider) -> Bank:
    return Bank(
        client, identity_provider.bearer("alice"), identity_provider.service_token()
    )


def legs(sender: str, receiver: str, amount: str) -> tuple[Json, Json]:
    """Both legs of a transfer, which name each other's accounts."""
    leg: Json = {
        "kind": "operation",
        "type": "transfer",
        "booked_on": "2026-11-10",
        "amount": amount,
        "currency": "GEL",
    }
    return (
        {
            **leg,
            "account_ref": sender,
            "counter_account_ref": receiver,
            "direction": "out",
        },
        {
            **leg,
            "account_ref": receiver,
            "counter_account_ref": sender,
            "direction": "in",
        },
    )


async def at_once(
    *racers: Callable[[], Awaitable[Reply]],
) -> list[Reply | BaseException]:
    barrier = asyncio.Barrier(len(racers))

    async def released(racer: Callable[[], Awaitable[Reply]]) -> Reply:
        async with barrier:
            pass
        return await racer()

    return await asyncio.gather(*map(released, racers), return_exceptions=True)


async def committing(
    uow: UnitOfWork, bank: Bank, job: UUID, clock: FixedClock
) -> Reply:
    return await commit.commit(
        uow, clock, bank.owner, job, CommitRequest(expected_revision=1)
    )


async def test_a_commit_and_postings_by_hand_never_deadlock(
    client: TestClient, api_uow: UnitOfWork, alice: Bank, clock: FixedClock
) -> None:
    """The commit moves money both ways, so its postings lock both accounts in
    either order unless it locks them all at once. So do the transfers by hand."""
    [gel] = client.get(
        "/api/v1/assets", params={"identifier": "GEL"}, headers=alice.headers
    ).json()

    def transfer(sender: str, receiver: str, quantity: int) -> Awaitable[Reply]:
        body = {
            "type": "transfer",
            "from_account_id": sender,
            "to_account_id": receiver,
            "asset_id": gel["id"],
            "quantity": str(quantity),
            "sent_on": "2026-11-20",
            "received_on": "2026-11-20",
        }
        return ledger.create_operation(
            api_uow, alice.owner, OPERATIONS.validate_python(body)
        )

    for race in range(RACES):
        # Amounts of its own, so no earlier race's record may be an item's.
        there, back = str(100 + race), str(200 + race)
        job = alice.imports(
            *legs("second", "first", there), *legs("first", "second", back)
        )

        found = await at_once(
            partial(committing, api_uow, alice, job, clock),
            lambda: transfer(alice.first, alice.second, 1),
            lambda: transfer(alice.second, alice.first, 1),
        )

        assert [each for each in found if isinstance(each, BaseException)] == [], race
    async with api_uow.owner_transaction(alice.owner) as session:
        posted = await session.scalar(select(func.count()).select_from(operations))
        total = await session.scalar(select(func.sum(movements.c.quantity)))
    assert posted == 2 + RACES * 4
    assert total == Decimal(20000)


async def test_two_imports_of_one_file_committed_at_once_post_it_once(
    api_uow: UnitOfWork, alice: Bank, clock: FixedClock
) -> None:
    """Neither has seen the other's records. The one that gets the accounts second
    matches again under their locks, and finds them."""
    for race in range(RACES):
        content = f"race {race}".encode()
        items = legs("first", "second", str(300 + race))
        jobs = [alice.imports(*items, content=content) for _ in range(2)]

        found = await at_once(
            *(partial(committing, api_uow, alice, job, clock) for job in jobs)
        )

        refused = [each for each in found if isinstance(each, BaseException)]
        assert [type(each) for each in refused] == [UnresolvedItems], race
    async with api_uow.owner_transaction(alice.owner) as session:
        posted = await session.scalar(select(func.count()).select_from(operations))
    assert posted == 2 + RACES

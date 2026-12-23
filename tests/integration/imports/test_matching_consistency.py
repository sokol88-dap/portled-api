"""Matching reads a record with several statements, and at a completion or a review it
holds no lock on the owner's accounts. A change that commits between two of them must
never pair one revision's facts with another's
(docs/import-pipeline.md#matching-after-a-bulk-commit).

The change is placed exactly, not raced: right after the statement that reads the
first part (docs/testing.md#concurrency-tests).
"""

from collections.abc import Awaitable, Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from pydantic import TypeAdapter
from sqlalchemy import Connection, event
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.util import await_

from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from src.imports import drafts, repository, results
from src.ledger import repository as ledger
from src.ledger import schemas, service
from src.ledger.core.records import SearchedQuantity
from support.controlled_extractor import ControlledExtractor
from support.drafts import commit_by_hand, import_items

if TYPE_CHECKING:
    from conftest import IdentityProvider

DAY = date(2026, 11, 10)
CORRECTIONS: TypeAdapter[schemas.CorrectionRequest] = TypeAdapter(
    schemas.CorrectionRequest
)

type Json = dict[str, Any]


def created(response: httpx2.Response) -> str:
    assert response.status_code == 201, response.text
    record_id: str = response.json()["id"]
    return record_id


@dataclass(frozen=True, slots=True)
class Owner:
    client: TestClient
    headers: dict[str, str]
    owner_id: OwnerId
    current: str
    savings: str
    gel: str

    def post(self, operation: Json) -> str:
        return created(
            self.client.post("/api/v1/operations", json=operation, headers=self.headers)
        )

    def payment(self, kind: str, quantity: str = "100") -> Json:
        amount = "quantity" if kind == "cash_out" else "amount"
        return {
            "type": kind,
            "account_id": self.current,
            "asset_id": self.gel,
            amount: quantity,
            "booked_on": "2026-11-10",
        }

    def sending(self, sent_on: str = "2026-11-10") -> Json:
        return {
            "type": "transfer",
            "from_account_id": self.current,
            "to_account_id": self.savings,
            "asset_id": self.gel,
            "quantity": "100",
            "sent_on": sent_on,
        }

    def searched(self, account: str, quantity: int) -> SearchedQuantity:
        return SearchedQuantity(
            UUID(account), UUID(self.gel), Decimal(quantity), DAY, DAY
        )


@pytest.fixture
def alice(client: TestClient, identity_provider: IdentityProvider) -> Owner:
    headers = identity_provider.bearer("alice")
    bank = created(
        client.post(
            "/api/v1/institutions",
            json={"name": "Bank A", "type": "bank", "country": "GE"},
            headers=headers,
        )
    )
    body = {
        "kind": "bank",
        "tracking_mode": "ledger",
        "institution_id": bank,
        "currencies": ["GEL"],
        "allow_negative": True,
    }
    current, savings = (
        created(
            client.post(
                "/api/v1/accounts", json={**body, "label": label}, headers=headers
            )
        )
        for label in ("Current", "Savings")
    )
    [gel] = client.get(
        "/api/v1/assets", params={"identifier": "GEL"}, headers=headers
    ).json()
    owner_id = OwnerId(
        UUID(client.get("/api/v1/auth/me", headers=headers).json()["id"])
    )
    return Owner(client, headers, owner_id, current, savings, str(gel["id"]))


@contextmanager
def after_the_first_query_of(
    engine: AsyncEngine, table: str, change: Callable[[], Awaitable[object]]
) -> Generator[None]:
    """Run ``change`` in its own transaction right after the first query that reads
    ``table``."""
    ran = False

    def run_once(
        _connection: Connection,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        nonlocal ran
        if not ran and f"portled.{table}" in statement:
            ran = True
            await_(change())

    event.listen(engine.sync_engine, "after_cursor_execute", run_once)
    try:
        yield
    finally:
        event.remove(engine.sync_engine, "after_cursor_execute", run_once)
    assert ran


def correcting(
    uow: UnitOfWork, owner: Owner, operation: str, change: Mapping[str, object]
) -> Callable[[], Awaitable[object]]:
    request = CORRECTIONS.validate_python(
        {"expected_revision": 1, "reason": "A mistake", **change}
    )
    return lambda: service.correct_operation(
        uow, owner.owner_id, UUID(operation), request
    )


async def test_a_transfer_corrected_meanwhile_keeps_the_revision_its_facts_are_of(
    api_engine: AsyncEngine, api_uow: UnitOfWork, alice: Owner
) -> None:
    """The receipt is taken against that revision. With the later one, a commit would
    accept a receipt that was matched to facts the owner has since corrected."""
    sent = alice.post(alice.sending())
    correct = correcting(
        api_uow, alice, sent, {"replace": alice.sending(sent_on="2026-11-09")}
    )

    async with api_uow.owner_transaction(alice.owner_id) as session:
        with after_the_first_query_of(api_engine, "movements", correct):
            [found] = await ledger.pending_transfers(
                session, [alice.searched(alice.savings, 100)]
            )

    assert (found.operation_id, found.sent_on, found.revision) == (UUID(sent), DAY, 1)


async def test_a_leg_keeps_the_type_its_operation_had_when_it_was_read(
    api_engine: AsyncEngine, api_uow: UnitOfWork, alice: Owner
) -> None:
    """A fee booked on its own isn't one that a larger operation itemises, which
    matching tells by the operation's type."""
    fee = alice.post(alice.payment("fee"))
    correct = correcting(api_uow, alice, fee, {"replace": alice.payment("cash_out")})

    async with api_uow.owner_transaction(alice.owner_id) as session:
        with after_the_first_query_of(api_engine, "movements", correct):
            [leg] = await ledger.legs_of_operations(session, [UUID(fee)])

    assert (leg.role, leg.operation_type) == ("fee", "fee")


async def test_an_operation_voided_meanwhile_is_no_record(
    api_engine: AsyncEngine, api_uow: UnitOfWork, alice: Owner
) -> None:
    paid, sent = (
        alice.post(alice.payment("cash_out", "7")),
        alice.post(alice.sending()),
    )

    async with api_uow.owner_transaction(alice.owner_id) as session:
        void = correcting(api_uow, alice, paid, {"void": True})
        with after_the_first_query_of(api_engine, "movements", void):
            legs = await ledger.legs_of_quantities(
                session, [alice.searched(alice.current, -7)]
            )
        void = correcting(api_uow, alice, sent, {"void": True})
        with after_the_first_query_of(api_engine, "movements", void):
            pending = await ledger.pending_transfers(
                session, [alice.searched(alice.savings, 100)]
            )

    assert (legs, pending) == ([], [])


async def test_a_balance_superseded_meanwhile_is_no_record(
    api_engine: AsyncEngine, api_uow: UnitOfWork, alice: Owner
) -> None:
    """Whether matching looks for the balance, or an item is linked to it."""

    def observed(quantity: str, **fields: object) -> schemas.SnapshotRequest:
        return schemas.SnapshotRequest.model_validate(
            {
                "account_id": alice.current,
                "asset_id": alice.gel,
                "observed_on": "2026-11-10",
                "quantity": quantity,
                "purpose": "statement",
                "source": "Entered by hand",
                **fields,
            }
        )

    async def record(request: schemas.SnapshotRequest) -> UUID:
        return (await service.record_snapshot(api_uow, alice.owner_id, request)).id

    searched, linked = await record(observed("7")), await record(observed("8"))
    kept = await record(observed("7"))

    async def supersede_both() -> None:
        for mistaken in (searched, linked):
            await record(observed("9", supersedes_id=str(mistaken), reason="A mistake"))

    async with api_uow.owner_transaction(alice.owner_id) as session:
        with after_the_first_query_of(api_engine, "balance_snapshots", supersede_both):
            found = await ledger.active_snapshots(
                session, [alice.searched(alice.current, 7)], [linked]
            )

    assert [each.id for each in found] == [kept]


@pytest.mark.usefixtures("empty_queue")
async def test_a_commit_of_the_same_file_meanwhile_is_seen_whole(
    api_engine: AsyncEngine,
    api_uow: UnitOfWork,
    client: TestClient,
    identity_provider: IdentityProvider,
    alice: Owner,
) -> None:
    extractor = ControlledExtractor(client, identity_provider.service_token())
    rows: list[Json] = [
        {
            "kind": "operation",
            "type": "cash_out",
            "account_ref": "current",
            "booked_on": "2026-11-10",
            "amount": "12",
            "currency": "GEL",
            "direction": "out",
        }
    ] * 3
    first, second = (
        import_items(
            client, extractor, alice.headers, {"current": alice.current}, rows, b"file"
        )
        for _ in range(2)
    )
    paid = {seq: alice.post(alice.payment("cash_out", "12")) for seq in (1, 2, 3)}

    async def commit() -> None:
        await commit_by_hand(api_uow, alice.owner_id, first, paid)

    async with api_uow.owner_transaction(alice.owner_id) as session:
        job = await repository.find_import(session, UUID(second))
        assert job is not None
        assert job.attempt_id is not None
        draft = await drafts.read_draft(session, job.attempt_id)
        reading = await results.reading_of(
            session, job.attempt_id, {"current": UUID(alice.current)}, draft.edits
        )
        facts = await results.facts_of(session, reading, draft.item_ids)
        with after_the_first_query_of(api_engine, "evidence_refs", commit):
            found = await results.matched(
                session, job.file.id, list(facts.values()), {}
            )

    # Three equal rows, each told apart by its place in the file.
    assert [str(each.proposal and each.proposal.target_id) for each in found] in (
        list(paid.values()),
        # Or the commit came too late to be seen, in every row alike.
        ["None"] * 3,
    )

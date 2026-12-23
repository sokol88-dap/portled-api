"""What matching reads from the owner's records when an attempt completes, under the
runtime role (docs/import-pipeline.md#ledger-matching). The rules themselves are
unit tests'."""

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.catalog import repository as catalog
from src.catalog.tables import deposit_terms
from src.common.ids import OwnerId, new_id
from src.db.errors import violated_constraint
from src.db.uow import UnitOfWork
from src.imports import results
from src.imports.core import matching
from src.imports.core.facts import ItemFacts
from src.imports.tables import evidence_links, evidence_refs
from src.ledger import repository as ledger
from src.ledger.core.records import SearchedQuantity
from src.ledger.tables import operation_sources, operations
from support.controlled_extractor import ControlledExtractor, recorded
from support.drafts import Draft, commit_by_hand, drafts, record_source

if TYPE_CHECKING:
    from conftest import IdentityProvider

pytestmark = pytest.mark.usefixtures("empty_queue")

IMPORTS = "/api/v1/imports"
ACCOUNTS = "/api/v1/accounts"
INSTITUTIONS = "/api/v1/institutions"
ASSETS = "/api/v1/assets"
OPERATIONS = "/api/v1/operations"
SNAPSHOTS = "/api/v1/balance-snapshots"
ME = "/api/v1/auth/me"
FIXTURE = "a08_statement"
# Canonical and made up, with a valid check digit.
ISIN = "XS0000000017"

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
    bank: str

    def account(self, kind: str = "bank", currencies: Sequence[str] = ("GEL",)) -> str:
        body = {
            "kind": kind,
            "label": f"{kind} {new_id()}",
            "tracking_mode": "ledger",
            "institution_id": self.bank,
            "currencies": list(currencies),
            "allow_negative": True,
        }
        return self.created(ACCOUNTS, body)

    def created(self, path: str, body: Json) -> str:
        return created(self.client.post(path, json=body, headers=self.headers))

    def gel(self) -> str:
        found = self.client.get(
            ASSETS, params={"identifier": "GEL"}, headers=self.headers
        )
        return str(found.json()[0]["id"])

    def security(self, scheme: str, value: str, **identifier: str) -> str:
        identifiers = [{"scheme": scheme, "value": value, **identifier}]
        return self.created(
            ASSETS,
            {"class": "security", "name": value, "identifiers": identifiers},
        )

    def post(self, kind: str, account: str, **facts: str) -> str:
        return self.created(OPERATIONS, {"type": kind, "account_id": account, **facts})

    def correct(self, operation: str, **change: object) -> None:
        response = self.client.post(
            f"{OPERATIONS}/{operation}/corrections",
            json={"expected_revision": 1, "reason": "A mistake", **change},
            headers=self.headers,
        )
        assert response.status_code == 201, response.text


def owner_named(client: TestClient, headers: dict[str, str]) -> Owner:
    bank = created(
        client.post(
            INSTITUTIONS,
            json={"name": "Bank A", "type": "bank", "country": "GE"},
            headers=headers,
        )
    )
    owner_id = OwnerId(UUID(client.get(ME, headers=headers).json()["id"]))
    return Owner(client, headers, owner_id, bank)


@pytest.fixture
def alice(client: TestClient, identity_provider: IdentityProvider) -> Owner:
    return owner_named(client, identity_provider.bearer("alice"))


@pytest.fixture
def extractor(
    client: TestClient, identity_provider: IdentityProvider
) -> ControlledExtractor:
    return ControlledExtractor(client, identity_provider.service_token())


def item(**fields: object) -> Json:
    """A cash payment of the current account, unless ``fields`` say otherwise."""
    return {
        "kind": "operation",
        "type": "cash_out",
        "account_ref": "current",
        "booked_on": "2026-11-10",
        "amount": "100",
        "currency": "GEL",
        "direction": "out",
        **fields,
    }


def units(value: str, quantity: str, **fields: object) -> Json:
    return item(
        type="cash_in",
        direction="in",
        amount=None,
        currency=None,
        asset_hint=value,
        quantity=quantity,
        **fields,
    )


def chunk_body(
    chunk_no: int, items: list[Json], accounts: dict[str, str], *, headed: bool = False
) -> Json:
    """Chunk ``chunk_no`` with ``items``, each cited by a row of its own, and the
    accounts suggested for their refs. With ``headed``, each cites a heading row
    for its account too."""
    body = recorded(FIXTURE, "chunk-1")
    refs = [f"c{chunk_no}-{number}" for number in range(1, len(items) + 1)]
    heading = [f"c{chunk_no}-heading"] if headed else []
    body["chunk_no"] = chunk_no
    body["fragments"] = [
        {
            "ref": ref,
            "kind": "rows",
            "locator": f"rows:{ref}",
            "row_start": 1,
            "row_end": 1,
            "text": "a row",
            "ocr": False,
        }
        for ref in [*refs, *heading]
    ]
    body["sections"] = []
    body["accounts"] = [
        {"ref": ref, "suggested_account_id": account}
        for ref, account in accounts.items()
    ]
    body["items"] = [
        {
            **stated,
            "item_no": number,
            "evidence": [
                {"fields": [field], "fragment_refs": [cited], "excerpt": "a row"}
                for field, cited in [
                    ("amount", ref),
                    *(("account_ref", each) for each in heading),
                ]
            ],
        }
        for number, (stated, ref) in enumerate(zip(items, refs, strict=True), start=1)
    ]
    return body


def extracted(
    owner: Owner,
    extractor: ControlledExtractor,
    accounts: dict[str, str],
    *chunks: list[Json],
    content: bytes | None = None,
    headed: bool = False,
) -> str:
    """Upload a statement and extract ``chunks`` of items from it."""
    response = owner.client.post(
        IMPORTS,
        files={"file": ("statement.csv", content or str(new_id()).encode())},
        headers=owner.headers,
    )
    assert response.status_code == 202, response.text
    assert extractor.claim().status_code == 200
    for chunk_no, items in enumerate(chunks, start=1):
        body = chunk_body(chunk_no, items, accounts, headed=headed)
        saved = extractor.put_chunk(chunk_no, body)
        assert saved.status_code == 201, saved.text
    complete = {**recorded(FIXTURE, "complete"), "chunk_count": len(chunks)}
    completed = extractor.complete(complete)
    assert completed.status_code == 200, completed.text
    return extractor.job_id()


def offered(target: str, rule: str, kind: str = "operation") -> Json:
    return {"rule": rule, "target_kind": kind, "target_id": target}


CREATE = Draft([], {"decision": "create"})


async def test_legs_of_different_chunks_are_joined(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    accounts = {"current": alice.account(), "savings": alice.account()}
    sent = item(type="transfer", counter_account_ref="savings")
    received = item(
        type="transfer",
        direction="in",
        account_ref="savings",
        counter_account_ref="current",
    )

    job = extracted(alice, extractor, accounts, [sent, item()], [received])

    assert await drafts(api_uow, alice.owner_id, job) == {
        1: Draft([], {"decision": "create", "with_item_id": 3}),
        2: CREATE,
        3: Draft([], {"decision": "create", "with_item_id": 1}),
    }


async def test_the_smallest_quantity_is_found_exactly(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    current = alice.account()
    share = alice.security("isin", ISIN)
    smallest = "0.000000000000000001"
    bought = alice.post(
        "cash_in", current, asset_id=share, quantity=smallest, booked_on="2026-11-10"
    )

    job = extracted(
        alice,
        extractor,
        {"current": current},
        [units(ISIN, smallest), units(ISIN, "0.000000000000000002")],
    )

    assert await drafts(api_uow, alice.owner_id, job) == {
        1: Draft([offered(bought, "same_amount")], None),
        2: CREATE,
    }


async def test_a_security_is_matched_only_by_an_identifier_of_one_asset(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    """One ticker on two exchanges names two assets, so it names neither."""
    current = alice.account()
    share = alice.security("isin", ISIN)
    first = alice.security("ticker", "ABC", exchange="XAAA")
    alice.security("ticker", "ABC", exchange="XBBB")
    held = [
        alice.post(
            "cash_in", current, asset_id=asset, quantity="2", booked_on="2026-11-10"
        )
        for asset in (share, first)
    ]

    job = extracted(
        alice,
        extractor,
        {"current": current},
        [units(ISIN, "2"), units("ABC", "2"), units(ISIN.lower(), "2")],
    )

    assert await drafts(api_uow, alice.owner_id, job) == {
        1: Draft([offered(held[0], "same_amount")], None),
        2: Draft([], None),
        3: Draft([], None),
    }


async def test_voided_operations_and_corrected_legs_never_match(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    current = alice.account()
    payment = {"asset_id": alice.gel(), "booked_on": "2026-11-10"}
    voided = alice.post("cash_out", current, quantity="100", **payment)
    await record_source(api_uow, alice.owner_id, voided, current, "T-1")
    alice.correct(voided, void=True)
    corrected = alice.post("cash_out", current, quantity="70", **payment)
    alice.correct(
        corrected,
        replace={
            "type": "cash_out",
            "account_id": current,
            "quantity": "75",
            **payment,
        },
    )

    job = extracted(
        alice,
        extractor,
        {"current": current},
        [item(external_id="T-1"), item(amount="70"), item(amount="75")],
    )

    assert await drafts(api_uow, alice.owner_id, job) == {
        1: CREATE,
        2: CREATE,
        3: Draft([offered(corrected, "same_amount")], None),
    }


async def test_only_a_pending_transfer_to_this_account_is_received(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    current, savings, other = alice.account(), alice.account(), alice.account()
    gel = alice.gel()

    def transfer(to: str, **facts: str) -> str:
        return alice.created(
            OPERATIONS,
            {
                "type": "transfer",
                "from_account_id": current,
                "to_account_id": to,
                "asset_id": gel,
                "quantity": "100",
                "sent_on": "2026-11-08",
                **facts,
            },
        )

    waiting = transfer(savings)
    transfer(other)
    # Received more than three days before the row, so no entry that states it.
    transfer(savings, sent_on="2026-11-05", received_on="2026-11-06")
    received = item(type="transfer", direction="in", account_ref="savings")

    job = extracted(alice, extractor, {"savings": savings}, [received])

    found = (await drafts(api_uow, alice.owner_id, job))[1]
    assert found.proposal == {
        "decision": "link",
        "target_id": waiting,
        "received_on": "2026-11-10",
        "expected_revision": 1,
    }
    assert found.candidates[0] == offered(waiting, "pending_transfer")


@pytest.mark.parametrize("fee_id", [None, "F-1"], ids=["no-id", "its-own-id"])
async def test_the_fee_of_a_linked_transfer_is_still_offered_it(
    api_uow: UnitOfWork,
    extractor: ControlledExtractor,
    alice: Owner,
    fee_id: str | None,
) -> None:
    current, savings = alice.account(), alice.account()
    gel = alice.gel()
    transfer = alice.created(
        OPERATIONS,
        {
            "type": "transfer",
            "from_account_id": current,
            "to_account_id": savings,
            "asset_id": gel,
            "quantity": "500",
            "sent_on": "2026-11-10",
            "received_on": "2026-11-10",
            "fees": [{"account_id": current, "asset_id": gel, "quantity": "2"}],
        },
    )
    await record_source(api_uow, alice.owner_id, transfer, current, "TR-7")
    sending = item(
        type="transfer",
        amount="500",
        counter_account_ref="savings",
        external_id="TR-7",
    )

    job = extracted(
        alice,
        extractor,
        {"current": current, "savings": savings},
        [sending, item(type="fee", amount="2", external_id=fee_id)],
    )

    assert await drafts(api_uow, alice.owner_id, job) == {
        1: Draft(
            [offered(transfer, "external_id")],
            {"decision": "link", "target_id": transfer},
        ),
        2: Draft([offered(transfer, "same_amount")], None),
    }


async def test_the_sending_of_a_transfer_received_by_another_row_is_still_offered_it(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    """The receiving account's statement row calls it a payment in, so nothing
    joins it to the sending leg."""
    current, savings = alice.account(), alice.account()
    transfer = alice.created(
        OPERATIONS,
        {
            "type": "transfer",
            "from_account_id": current,
            "to_account_id": savings,
            "asset_id": alice.gel(),
            "quantity": "500",
            "sent_on": "2026-11-10",
        },
    )
    sending = item(type="transfer", amount="500", counter_account_ref="savings")
    receipt = item(type="cash_in", direction="in", amount="500", account_ref="savings")

    job = extracted(
        alice,
        extractor,
        {"current": current, "savings": savings},
        [sending, receipt],
    )

    assert await drafts(api_uow, alice.owner_id, job) == {
        1: Draft([offered(transfer, "same_amount")], None),
        2: Draft(
            [offered(transfer, "pending_transfer")],
            {
                "decision": "link",
                "target_id": transfer,
                "received_on": "2026-11-10",
                "expected_revision": 1,
            },
        ),
    }


async def test_a_pair_with_an_unmapped_leg_of_a_transfer_in_transit_completes(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    """The transfer's transit legs have no account, as the unmapped leg has
    none."""
    current, savings = alice.account(), alice.account()
    transfer = alice.created(
        OPERATIONS,
        {
            "type": "transfer",
            "from_account_id": current,
            "to_account_id": savings,
            "asset_id": alice.gel(),
            "quantity": "300",
            "sent_on": "2026-11-08",
            "received_on": "2026-11-10",
        },
    )
    await record_source(api_uow, alice.owner_id, transfer, current, "TR-7")
    both: Json = {"type": "transfer", "amount": "300", "external_id": "TR-7"}
    sending = item(counter_account_ref="savings", **both)
    receipt = item(
        direction="in",
        account_ref="savings",
        counter_account_ref="current",
        **both,
    )

    job = extracted(alice, extractor, {"current": current}, [sending, receipt])

    found = await drafts(api_uow, alice.owner_id, job)
    assert [draft.proposal for draft in found.values()] == [None, None]
    assert found[1].candidates == [
        offered(transfer, "external_id"),
        {"rule": "other_leg", "item_id": 2},
    ]
    assert found[2].candidates == [{"rule": "other_leg", "item_id": 1}]


async def test_a_receipt_that_a_recorded_entry_states_too_is_only_offered_both(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    current, savings, gel = alice.account(), alice.account(), alice.gel()
    paid_in = alice.post(
        "cash_in", savings, asset_id=gel, quantity="100", booked_on="2026-11-10"
    )
    transfer = alice.created(
        OPERATIONS,
        {
            "type": "transfer",
            "from_account_id": current,
            "to_account_id": savings,
            "asset_id": gel,
            "quantity": "100",
            "sent_on": "2026-11-10",
        },
    )
    row = item(type="cash_in", direction="in", account_ref="savings")

    job = extracted(alice, extractor, {"savings": savings}, [row])

    assert await drafts(api_uow, alice.owner_id, job) == {
        1: Draft(
            [offered(transfer, "pending_transfer"), offered(paid_in, "same_amount")],
            None,
        )
    }


async def test_a_transfer_whose_receipt_is_called_a_cash_in_is_not_created_twice(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    accounts = {"current": alice.account(), "savings": alice.account()}
    sent = item(type="transfer", amount="300", counter_account_ref="savings")
    paid_in = item(type="cash_in", direction="in", amount="300", account_ref="savings")

    job = extracted(alice, extractor, accounts, [sent], [paid_in])

    assert await drafts(api_uow, alice.owner_id, job) == {
        1: Draft([{"rule": "other_leg", "item_id": 2}], None),
        2: Draft([{"rule": "other_leg", "item_id": 1}], None),
    }


async def test_a_balance_observed_four_days_away_is_no_candidate(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    current = alice.account()
    alice.created(
        SNAPSHOTS,
        {
            "account_id": current,
            "asset_id": alice.gel(),
            "observed_on": "2026-11-06",
            "quantity": "100",
            "purpose": "statement",
            "source": "Bank A statement",
        },
    )
    balance = item(kind="balance_snapshot", type=None, direction=None)

    job = extracted(alice, extractor, {"current": current}, [balance])

    assert await drafts(api_uow, alice.owner_id, job) == {1: CREATE}


async def test_a_re_upload_links_what_was_corrected_after_its_commit(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    """The record holds another amount now, so only the file's commit finds it."""
    current = alice.account()
    payment = {"asset_id": alice.gel(), "booked_on": "2026-11-10"}
    paid = alice.post("cash_out", current, quantity="100", **payment)
    accounts = {"current": current}
    first = extracted(alice, extractor, accounts, [item()], content=b"corrected")
    await commit_by_hand(api_uow, alice.owner_id, first, {1: paid})
    alice.correct(
        paid,
        replace={
            "type": "cash_out",
            "account_id": current,
            "quantity": "105",
            **payment,
        },
    )

    job = extracted(alice, extractor, accounts, [item()], content=b"corrected")

    assert await drafts(api_uow, alice.owner_id, job) == {
        1: Draft([offered(paid, "reupload")], {"decision": "link", "target_id": paid})
    }


async def test_a_superseded_balance_is_no_candidate(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    current = alice.account()
    observed: Json = {
        "account_id": current,
        "asset_id": alice.gel(),
        "observed_on": "2026-11-10",
        "purpose": "statement",
        "source": "Bank A statement",
    }
    superseded = alice.created(SNAPSHOTS, {**observed, "quantity": "100"})
    active = alice.created(
        SNAPSHOTS,
        {
            **observed,
            "quantity": "120",
            "supersedes_id": superseded,
            "reason": "A mistake",
        },
    )
    balance = item(kind="balance_snapshot", type=None, direction=None)

    job = extracted(
        alice,
        extractor,
        {"current": current},
        [balance, {**balance, "amount": "120"}],
    )

    assert await drafts(api_uow, alice.owner_id, job) == {
        1: CREATE,
        2: Draft([offered(active, "same_amount", "balance_snapshot")], None),
    }


@pytest.mark.parametrize("kind", ["balance_snapshot", "deposit_terms"])
async def test_a_re_upload_links_the_balance_or_the_terms_of_the_same_file(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner, kind: str
) -> None:
    deposit = alice.account("term_deposit")
    if kind == "balance_snapshot":
        stated = item(kind=kind, type=None, direction=None)
        record = alice.created(
            SNAPSHOTS,
            {
                "account_id": deposit,
                "asset_id": alice.gel(),
                "observed_on": "2026-11-10",
                "quantity": "100",
                "purpose": "statement",
                "source": "Bank A statement",
            },
        )
    else:
        terms = {
            "effective_on": "2026-11-10",
            "rate": "4",
            "rate_unit": "percent_per_year",
        }
        stated = item(kind="contract_terms", type=None, direction=None, terms=terms)
        response = alice.client.patch(
            f"{ACCOUNTS}/{deposit}", json={"terms": terms}, headers=alice.headers
        )
        assert response.status_code == 200, response.text
        async with api_uow.owner_transaction(alice.owner_id) as session:
            record = str(await session.scalar(select(deposit_terms.c.id)))
    accounts = {"current": deposit}
    first = extracted(alice, extractor, accounts, [stated], content=b"terms")
    await commit_by_hand(api_uow, alice.owner_id, first, {1: record}, kind)

    job = extracted(alice, extractor, accounts, [stated], content=b"terms")

    assert await drafts(api_uow, alice.owner_id, job) == {
        1: Draft(
            [offered(record, "reupload", kind)],
            {"decision": "link", "target_id": record},
        )
    }


async def test_only_the_same_files_commit_is_a_re_upload(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    current = alice.account()
    paid = alice.post(
        "cash_out",
        current,
        asset_id=alice.gel(),
        quantity="100",
        booked_on="2026-11-10",
    )
    accounts = {"current": current}
    first = extracted(alice, extractor, accounts, [item()], content=b"one file")
    await commit_by_hand(api_uow, alice.owner_id, first, {1: paid})

    job = extracted(alice, extractor, accounts, [item()], content=b"another file")

    assert await drafts(api_uow, alice.owner_id, job) == {
        1: Draft([offered(paid, "same_amount")], None)
    }


async def test_a_transfer_received_by_a_correction_is_not_received_again(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    """The correction keeps the pending revision's legs, no longer current."""
    current, savings = alice.account(), alice.account()
    facts: Json = {
        "type": "transfer",
        "from_account_id": current,
        "to_account_id": savings,
        "asset_id": alice.gel(),
        "quantity": "100",
        "sent_on": "2026-11-08",
    }
    transfer = alice.created(OPERATIONS, facts)
    alice.correct(transfer, replace={**facts, "received_on": "2026-11-09"})
    received = item(type="transfer", direction="in", account_ref="savings")

    job = extracted(alice, extractor, {"savings": savings}, [received])

    assert await drafts(api_uow, alice.owner_id, job) == {
        1: Draft([offered(transfer, "same_amount")], None)
    }


async def test_a_superseded_balance_of_the_same_file_is_not_linked_again(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    current = alice.account()
    observed: Json = {
        "account_id": current,
        "asset_id": alice.gel(),
        "observed_on": "2026-11-10",
        "purpose": "statement",
        "source": "Bank A statement",
    }
    committed = alice.created(SNAPSHOTS, {**observed, "quantity": "100"})
    balance = item(kind="balance_snapshot", type=None, direction=None)
    accounts = {"current": current}
    first = extracted(alice, extractor, accounts, [balance], content=b"balances")
    await commit_by_hand(
        api_uow, alice.owner_id, first, {1: committed}, "balance_snapshot"
    )
    correction = {"supersedes_id": committed, "reason": "A mistake"}
    alice.created(SNAPSHOTS, {**observed, **correction, "quantity": "120"})

    job = extracted(alice, extractor, accounts, [balance], content=b"balances")

    assert await drafts(api_uow, alice.owner_id, job) == {1: CREATE}


async def test_only_statements_give_the_external_ids_that_are_matched(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    current = alice.account()
    paid = UUID(
        alice.post(
            "cash_out",
            current,
            asset_id=alice.gel(),
            quantity="100",
            booked_on="2026-11-10",
        )
    )
    async with api_uow.owner_transaction(alice.owner_id) as session:
        await session.execute(
            insert(operation_sources).values(
                owner_id=alice.owner_id,
                id=new_id(),
                operation_id=paid,
                account_id=UUID(current),
                source_system="another_system",
                external_id="X-9",
            )
        )

        named = await ledger.operations_with_external_ids(
            session, matching.SOURCE_SYSTEM, [(UUID(current), "X-9")]
        )
        given = await ledger.external_ids_of(session, matching.SOURCE_SYSTEM, [paid])

    assert (named, given) == (set(), [])


@pytest.mark.parametrize("received_on", [None, "2026-11-09"], ids=["pending", "done"])
async def test_an_operation_marked_voided_never_matches(
    api_uow: UnitOfWork,
    extractor: ControlledExtractor,
    alice: Owner,
    received_on: str | None,
) -> None:
    """A void also retires its legs, but nothing in the schema says so: the
    queries check the status itself."""
    current, savings = alice.account(), alice.account()
    facts: Json = {
        "type": "transfer",
        "from_account_id": current,
        "to_account_id": savings,
        "asset_id": alice.gel(),
        "quantity": "100",
        "sent_on": "2026-11-08",
        "received_on": received_on,
    }
    transfer = alice.created(OPERATIONS, facts)
    async with api_uow.owner_transaction(alice.owner_id) as session:
        await session.execute(
            update(operations)
            .where(operations.c.id == UUID(transfer))
            .values(status="voided")
        )
    received = item(type="transfer", direction="in", account_ref="savings")

    job = extracted(alice, extractor, {"savings": savings}, [received])

    assert await drafts(api_uow, alice.owner_id, job) == {1: Draft([], None)}


async def test_one_asset_named_twice_by_a_value_is_still_that_asset(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    current = alice.account()
    share = alice.created(
        ASSETS,
        {
            "class": "security",
            "name": "Share T",
            "identifiers": [
                {"scheme": "ticker", "value": "TWO", "exchange": exchange}
                for exchange in ("XAAA", "XBBB")
            ],
        },
    )
    held = alice.post(
        "cash_in", current, asset_id=share, quantity="2", booked_on="2026-11-10"
    )

    job = extracted(alice, extractor, {"current": current}, [units("TWO", "2")])

    assert await drafts(api_uow, alice.owner_id, job) == {
        1: Draft([offered(held, "same_amount")], None)
    }


async def test_a_receipt_keeps_the_revision_its_transfer_had(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    current, savings = alice.account(), alice.account()
    facts: Json = {
        "type": "transfer",
        "from_account_id": current,
        "to_account_id": savings,
        "asset_id": alice.gel(),
        "quantity": "90",
        "sent_on": "2026-11-08",
    }
    transfer = alice.created(OPERATIONS, facts)
    alice.correct(transfer, replace={**facts, "quantity": "100"})
    received = item(type="transfer", direction="in", account_ref="savings")

    job = extracted(alice, extractor, {"savings": savings}, [received])

    assert (await drafts(api_uow, alice.owner_id, job))[1].proposal == {
        "decision": "link",
        "target_id": transfer,
        "received_on": "2026-11-10",
        "expected_revision": 2,
    }


def test_matching_runs_off_the_event_loop(
    extractor: ControlledExtractor, alice: Owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A large attempt takes seconds to match, and other requests go on."""
    on_a_loop: list[bool] = []
    match = matching.match

    def watched(
        items: Sequence[ItemFacts],
        records: matching.Records,
        decisions: Mapping[int, matching.Decision],
    ) -> list[matching.Outcome]:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_a_loop.append(False)
        else:
            on_a_loop.append(True)
        return match(items, records, decisions)

    monkeypatch.setattr(matching, "match", watched)

    extracted(alice, extractor, {"current": alice.account()}, [item()])

    assert on_a_loop == [False]


async def test_the_row_a_record_was_committed_from_is_known_by_all_its_fragments(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    """Both rows cite one heading, so only their own rows tell them apart."""
    current = alice.account()
    paid = alice.post(
        "cash_out",
        current,
        asset_id=alice.gel(),
        quantity="100",
        booked_on="2026-11-10",
    )
    accounts = {"current": current}
    rows = [item(), item()]
    first = extracted(alice, extractor, accounts, rows, content=b"headed", headed=True)
    await commit_by_hand(api_uow, alice.owner_id, first, {2: paid})

    job = extracted(alice, extractor, accounts, rows, content=b"headed", headed=True)

    assert await drafts(api_uow, alice.owner_id, job) == {
        1: Draft([offered(paid, "reupload")], None),
        2: Draft([offered(paid, "reupload")], {"decision": "link", "target_id": paid}),
    }


async def test_a_re_upload_links_the_balance_its_row_was_linked_to(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    """The owner linked the row to a balance of another amount, so only the
    file's commit finds it."""
    current = alice.account()
    observed = alice.created(
        SNAPSHOTS,
        {
            "account_id": current,
            "asset_id": alice.gel(),
            "observed_on": "2026-11-10",
            "quantity": "120",
            "purpose": "statement",
            "source": "Bank A statement",
        },
    )
    balance = item(kind="balance_snapshot", type=None, direction=None)
    accounts = {"current": current}
    first = extracted(alice, extractor, accounts, [balance], content=b"other sum")
    await commit_by_hand(
        api_uow, alice.owner_id, first, {1: observed}, "balance_snapshot"
    )

    job = extracted(alice, extractor, accounts, [balance], content=b"other sum")

    assert await drafts(api_uow, alice.owner_id, job) == {
        1: Draft(
            [offered(observed, "reupload", "balance_snapshot")],
            {"decision": "link", "target_id": observed},
        )
    }


async def test_a_draft_is_saved_and_matched_in_batches(
    extractor: ControlledExtractor, alice: Owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As many statements for thirty items as for one."""
    current = alice.account()
    save = results.save_draft
    statements: list[int] = []

    async def counted(
        session: AsyncSession, draft_of: results.DraftOf, chunk_count: int
    ) -> results.SavedDraft:
        sent: list[object] = []

        def note(*args: object) -> None:
            sent.append(args[2])

        event.listen(Engine, "before_cursor_execute", note)
        try:
            return await save(session, draft_of, chunk_count)
        finally:
            event.remove(Engine, "before_cursor_execute", note)
            statements.append(len(sent))

    monkeypatch.setattr(results, "save_draft", counted)

    for count in (1, 30):
        rows = [
            item(type="cash_in", direction="in", amount=str(n), external_id=f"T-{n}")
            for n in range(1, count + 1)
        ]
        extracted(alice, extractor, {"current": current}, rows)

    assert statements[0] == statements[1] > 0


async def test_every_batch_of_matches_is_stored(
    api_uow: UnitOfWork,
    extractor: ControlledExtractor,
    alice: Owner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(results, "_WRITE_BATCH", 2)

    job = extracted(alice, extractor, {"current": alice.account()}, [item()] * 5)

    found = await drafts(api_uow, alice.owner_id, job)
    assert [draft.proposal for draft in found.values()] == [{"decision": "create"}] * 5


def searched(
    account: str, asset: str, quantity: str, on: str = "2026-11-10"
) -> SearchedQuantity:
    day = date.fromisoformat(on)
    return SearchedQuantity(UUID(account), UUID(asset), Decimal(quantity), day, day)


async def test_each_ledger_query_reads_only_what_is_searched(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    """The rules pass over anything more, so no result would show a query that
    reads too much."""
    current, savings, other = alice.account(), alice.account(), alice.account()
    gel, share = alice.gel(), alice.security("isin", ISIN)

    def paid(account: str = current, **facts: str) -> str:
        given = {"asset_id": gel, "quantity": "100", "booked_on": "2026-11-10"}
        return alice.post("cash_out", account, **{**given, **facts})

    def sent(to: str = savings, **facts: str) -> str:
        given = {
            "type": "transfer",
            "from_account_id": current,
            "to_account_id": to,
            "asset_id": gel,
            "quantity": "100",
            "sent_on": "2026-11-08",
        }
        return alice.created(OPERATIONS, {**given, **facts})

    # The ledger lets no security go below zero.
    alice.post(
        "cash_in", current, asset_id=share, quantity="500", booked_on="2026-11-01"
    )
    wanted = paid()
    another = paid(savings)
    paid(asset_id=share)
    paid(quantity="101")
    paid(booked_on="2026-11-09")
    paid(booked_on="2026-11-11")
    waiting = sent()
    sent(other)
    sent(asset_id=share)
    sent(quantity="101")
    sent(sent_on="2026-11-07")
    sent(sent_on="2026-11-09")
    sent(received_on="2026-11-08")
    await record_source(api_uow, alice.owner_id, wanted, current, "T-1")
    await record_source(api_uow, alice.owner_id, another, savings, "T-2")
    third = paid()
    await record_source(api_uow, alice.owner_id, third, current, "T-3")
    same_sum = [UUID(wanted), UUID(third)]

    async with api_uow.owner_transaction(alice.owner_id) as session:
        by_quantity = await ledger.legs_of_quantities(
            session, [searched(current, gel, "-100")]
        )
        by_operation = await ledger.legs_of_operations(session, [UUID(wanted)])
        # T-2 is the ID of an operation at the savings account.
        named = await ledger.operations_with_external_ids(
            session,
            matching.SOURCE_SYSTEM,
            [(UUID(current), "T-1"), (UUID(current), "T-2")],
        )
        ids = await ledger.external_ids_of(
            session, matching.SOURCE_SYSTEM, [UUID(wanted)]
        )
        pending = await ledger.pending_transfers(
            session, [searched(savings, gel, "100", "2026-11-08")]
        )
        # The sending leg moves less than nothing: only transit is read.
        outward = await ledger.pending_transfers(
            session, [searched(savings, gel, "-100", "2026-11-08")]
        )

    assert sorted(leg.operation_id for leg in by_quantity) == sorted(same_sum)
    assert [leg.operation_id for leg in by_operation] == [UUID(wanted)]
    assert named == {UUID(wanted)}
    assert [source.external_id for source in ids] == ["T-1"]
    assert [transfer.operation_id for transfer in pending] == [UUID(waiting)]
    assert outward == []


async def test_the_balance_query_reads_only_what_is_searched_or_named(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    current, savings = alice.account(), alice.account()
    gel, share = alice.gel(), alice.security("isin", ISIN)

    def observed(account: str = current, **facts: str) -> str:
        body = {
            "account_id": account,
            "asset_id": gel,
            "observed_on": "2026-11-10",
            "quantity": "100",
            "purpose": "statement",
            "source": "Bank A statement",
        }
        return alice.created(SNAPSHOTS, {**body, **facts})

    wanted = observed()
    named = observed(savings, quantity="7")
    observed(savings)
    observed(asset_id=share)
    observed(quantity="101")
    observed(observed_on="2026-11-09")
    observed(observed_on="2026-11-11")

    async with api_uow.owner_transaction(alice.owner_id) as session:
        found = await ledger.active_snapshots(
            session, [searched(current, gel, "100")], [UUID(named)]
        )

    assert {each.id for each in found} == {UUID(wanted), UUID(named)}


async def test_each_catalog_query_reads_only_what_is_named(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    share = alice.security("isin", ISIN)
    alice.security("ticker", "ABC", exchange="XAAA")
    terms = {
        "effective_on": "2026-11-10",
        "rate": "4",
        "rate_unit": "percent_per_year",
    }
    for deposit in (alice.account("term_deposit"), alice.account("term_deposit")):
        response = alice.client.patch(
            f"{ACCOUNTS}/{deposit}", json={"terms": terms}, headers=alice.headers
        )
        assert response.status_code == 200, response.text

    # An account makes the fiat asset of each of its currencies.
    alice.account(currencies=["USD"])

    async with api_uow.owner_transaction(alice.owner_id) as session:
        fiat = await catalog.fiat_asset_ids(session, ["GEL"])
        identified = await catalog.identified_assets(session, [ISIN])
        first, _ = await session.scalars(select(deposit_terms.c.id))
        accounts = await catalog.terms_accounts(session, [first])

    assert list(fiat) == ["GEL"]
    assert identified == {ISIN: UUID(share)}
    assert list(accounts) == [first]


async def test_evidence_cannot_be_linked_to_another_owners_record(
    api_uow: UnitOfWork,
    extractor: ControlledExtractor,
    alice: Owner,
    client: TestClient,
    identity_provider: IdentityProvider,
) -> None:
    boris = owner_named(client, identity_provider.bearer("boris"))
    current = alice.account()
    alices = alice.post(
        "cash_out",
        current,
        asset_id=alice.gel(),
        quantity="1",
        booked_on="2026-11-10",
    )
    extracted(boris, extractor, {"current": boris.account()}, [item()])

    with pytest.raises(IntegrityError) as refused:
        async with api_uow.owner_transaction(boris.owner_id) as session:
            evidence = await session.scalar(select(evidence_refs.c.id))
            await session.execute(
                insert(evidence_links).values(
                    owner_id=boris.owner_id,
                    id=new_id(),
                    evidence_ref_id=evidence,
                    target_kind="operation",
                    operation_id=UUID(alices),
                )
            )

    assert (
        violated_constraint(refused.value)
        == "fk_evidence_links_owner_id_operation_id_operations"
    )

"""The owner's review of an import (docs/import-pipeline.md#review): the draft items
over HTTP, and the edits, account mappings and decisions on them, under the runtime
role. The rules themselves are unit tests'."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, event, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.util import await_

from src.catalog.tables import deposit_terms
from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork
from src.imports import drafts, results, review
from src.imports.schemas import ItemChange, ItemFilters
from src.imports.tables import (
    draft_items,
    import_account_refs,
    import_attempts,
    import_jobs,
)
from src.ledger.core.corrections import StaleRevision
from support.controlled_extractor import CSV_BANK_A, ControlledExtractor, recorded
from support.drafts import commit_by_hand, record_source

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
RACES = 20
# The fields a row's one citation supports.
CITED = ["kind", "type", "booked_on", "amount", "currency", "direction", "terms"]

type Json = dict[str, Any]


def created(response: httpx2.Response) -> str:
    assert response.status_code == 201, response.text
    record_id: str = response.json()["id"]
    return record_id


def error_of(response: httpx2.Response) -> Json:
    error: Json = response.json()["error"]
    return error


@dataclass(frozen=True, slots=True)
class Owner:
    client: TestClient
    headers: dict[str, str]
    owner_id: OwnerId
    bank: str

    def created(self, path: str, body: Json) -> str:
        return created(self.client.post(path, json=body, headers=self.headers))

    def account(self, kind: str = "bank") -> str:
        body = {
            "kind": kind,
            "label": f"{kind} {new_id()}",
            "tracking_mode": "ledger",
            "institution_id": self.bank,
            "currencies": ["GEL", "USD"],
            "allow_negative": True,
        }
        return self.created(ACCOUNTS, body)

    def gel(self) -> str:
        found = self.client.get(
            ASSETS, params={"identifier": "GEL"}, headers=self.headers
        )
        return str(found.json()[0]["id"])

    def paid(self, account: str, quantity: str = "100") -> str:
        return self.created(
            OPERATIONS,
            {
                "type": "cash_out",
                "account_id": account,
                "asset_id": self.gel(),
                "quantity": quantity,
                "booked_on": "2026-11-10",
            },
        )

    def sent(self, account: str, to: str, received_on: str | None = None) -> str:
        return self.created(
            OPERATIONS,
            {
                "type": "transfer",
                "from_account_id": account,
                "to_account_id": to,
                "asset_id": self.gel(),
                "quantity": "100",
                "sent_on": "2026-11-10",
                "received_on": received_on,
            },
        )


@dataclass(frozen=True, slots=True)
class Import:
    """An import in review, whose items a test names by their ``seq``."""

    owner: Owner
    id: str

    def get(self, **params: object) -> httpx2.Response:
        return self.owner.client.get(
            f"{IMPORTS}/{self.id}/items",
            params={name: str(value) for name, value in params.items()},
            headers=self.owner.headers,
        )

    def items(self, **params: object) -> dict[int, Json]:
        response = self.get(**params)
        assert response.status_code == 200, response.text
        return {item["seq"]: item for item in response.json()["items"]}

    def id_of(self, seq: int) -> str:
        item_id: str = self.items(limit=200)[seq]["id"]
        return item_id

    def revision(self) -> int:
        found = self.owner.client.get(
            f"{IMPORTS}/{self.id}", headers=self.owner.headers
        )
        revision: int = found.json()["revision"]
        return revision

    def patch(self, seq: int, **change: object) -> httpx2.Response:
        return self.owner.client.patch(
            f"{IMPORTS}/{self.id}/items/{self.id_of(seq)}",
            json=change,
            headers=self.owner.headers,
        )

    def change(self, seq: int, **change: object) -> Json:
        response = self.patch(seq, **change)
        assert response.status_code == 200, response.text
        body: Json = response.json()
        return body

    def refused(self, seq: int, **change: object) -> list[tuple[str, str]]:
        response = self.patch(seq, **change)
        assert response.status_code == 422, response.text
        return [(each["path"], each["reason"]) for each in error_of(response)["fields"]]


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
def boris(client: TestClient, identity_provider: IdentityProvider) -> Owner:
    return owner_named(client, identity_provider.bearer("boris"))


@pytest.fixture
def extractor(
    client: TestClient, identity_provider: IdentityProvider
) -> ControlledExtractor:
    return ControlledExtractor(client, identity_provider.service_token())


def payment(**fields: object) -> Json:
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


def sending(**fields: object) -> Json:
    return payment(type="transfer", **fields)


def receipt(**fields: object) -> Json:
    given: Json = {"account_ref": "savings", **fields}
    return payment(type="transfer", direction="in", **given)


def balance(role: str, amount: str, **fields: object) -> Json:
    given: Json = {"section_ref": "s1", "direction": None, "type": None, **fields}
    return payment(kind="balance_snapshot", balance_role=role, amount=amount, **given)


def imported(
    owner: Owner,
    extractor: ControlledExtractor,
    accounts: Mapping[str, str | None],
    *chunks: Sequence[Json],
    content: bytes | None = None,
) -> Import:
    """Upload a statement and extract ``chunks`` of items from it, each cited by a
    row of its own, with ``accounts`` suggested for their refs."""
    response = owner.client.post(
        IMPORTS,
        files={"file": ("statement.csv", content or str(new_id()).encode())},
        headers=owner.headers,
    )
    assert response.status_code == 202, response.text
    assert extractor.claim().status_code == 200
    for chunk_no, items in enumerate(chunks, start=1):
        body = recorded("a08_statement", "chunk-1")
        refs = [f"c{chunk_no}-{number}" for number in range(1, len(items) + 1)]
        body["chunk_no"] = chunk_no
        body["fragments"] = [
            {
                "ref": ref,
                "kind": "rows",
                "locator": f"rows:{ref}",
                "row_start": number,
                "row_end": number,
                "text": f"row {ref}",
                "ocr": False,
            }
            for number, ref in enumerate(refs, start=1)
        ]
        body["sections"] = [{"ref": "s1", "account_refs": [], "currency": "GEL"}]
        body["accounts"] = [
            {"ref": ref, "label": f"Account {ref}", "suggested_account_id": account}
            for ref, account in accounts.items()
        ]
        body["items"] = [
            {
                "evidence": [
                    {"fields": CITED, "fragment_refs": [ref], "excerpt": f"row {ref}"}
                ],
                **stated,
                "item_no": number,
            }
            for number, (stated, ref) in enumerate(
                zip(items, refs, strict=True), start=1
            )
        ]
        saved = extractor.put_chunk(chunk_no, body)
        assert saved.status_code == 201, saved.text
    complete = {**recorded("a08_statement", "complete"), "chunk_count": len(chunks)}
    completed = extractor.complete(complete)
    assert completed.status_code == 200, completed.text
    return Import(owner, extractor.job_id())


def codes(item: Json) -> list[str]:
    return [issue["code"] for issue in item["issues"]]


def seqs(items: Sequence[Json]) -> list[int]:
    return [item["seq"] for item in items]


async def stored(uow: UnitOfWork, draft: Import) -> list[tuple[Any, ...]]:
    """Every row a change could write."""
    async with uow.owner_transaction(draft.owner.owner_id) as session:
        found = [
            await session.execute(
                select(table).where(column == UUID(draft.id)).order_by(table.c.id)
            )
            for table, column in (
                (import_jobs, import_jobs.c.id),
                (draft_items, draft_items.c.job_id),
                (import_account_refs, import_account_refs.c.job_id),
            )
        ]
        return [tuple(row) for rows in found for row in rows]


async def reevaluated(uow: UnitOfWork, draft: Import) -> set[UUID]:
    """The items whose stored result a full evaluation of the draft would change."""
    async with uow.owner_transaction(draft.owner.owner_id) as session:
        job = (
            await session.execute(
                select(import_jobs).where(import_jobs.c.id == UUID(draft.id))
            )
        ).one()
        read = await drafts.read_draft(session, job.current_attempt_id)
        refs = await drafts.account_refs(session, job.current_attempt_id)
        reading = await results.reading_of(
            session,
            job.current_attempt_id,
            {each.ref: each.account_id for each in refs.values() if each.account_id},
            read.edits,
        )
        changed = await results.recheck(session, reading)
        facts = await results.facts_of(session, reading, read.item_ids)
        outcomes = await results.matched(
            session, job.file_id, list(facts.values()), read.decisions
        )
        return changed | await results.store_matches(session, outcomes)


# Editing fields.


async def test_an_ambiguous_currency_is_resolved_and_its_section_reconciled_again(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    draft = imported(
        alice,
        extractor,
        {"current": alice.account(), "savings": alice.account()},
        [balance("opening", "500"), payment(section_ref="s1", currency=None)],
        [balance("closing", "400"), payment(account_ref="savings", amount="7")],
    )
    before = draft.items()
    assert codes(before[2]) == [
        "currency_ambiguous",
        "reconciliation_insufficient_data",
    ]
    assert codes(before[1]) == ["reconciliation_insufficient_data"]
    assert before[2]["proposal"] is None

    changed = draft.change(2, expected_revision=1, edits={"currency": "GEL"})

    after = draft.items()
    assert changed["revision"] == draft.revision() == 2
    assert changed["item"] == after[2]
    assert after[2]["issues"] == []
    assert after[2]["proposal"]["decision"] == "create"
    # What was extracted stays beside what the owner says.
    assert after[2]["fields"] == before[2]["fields"]
    assert after[2]["fields"]["currency"] is None
    assert after[2]["edits"] == {"currency": "GEL"}
    # Both balances reconcile now. The other account's row keeps its result.
    assert [codes(after[seq]) for seq in (1, 3)] == [[], []]
    assert changed["affected"] == [after[1], after[3]]
    assert after[4] == before[4]
    assert await reevaluated(api_uow, draft) == set()


async def test_a_card_hold_in_an_unknown_dollar_is_classified_by_the_owner(
    client: TestClient, extractor: ControlledExtractor, alice: Owner
) -> None:
    """The recorded statement's item in "$" (A07). Its section is in lari, so the
    owner's currency has to win over the context."""
    response = client.post(
        IMPORTS,
        files={"file": ("statement.csv", b"any bytes")},
        headers=alice.headers,
    )
    extractor.fixture = CSV_BANK_A
    assert extractor.claim().status_code == 200
    for chunk_no in (1, 2):
        assert extractor.put_chunk(chunk_no).status_code == 201
    assert extractor.complete().status_code == 200
    draft = Import(alice, response.json()["import_id"])
    [hold] = draft.items(kind="unclassified").values()
    assert "currency_ambiguous" in codes(hold)

    changed = draft.change(
        hold["seq"],
        edits={
            "kind": "operation",
            "type": "cash_out",
            "direction": "out",
            "currency": "USD",
        },
    )

    assert codes(changed["item"]) == [
        "account_unmapped",
        "reconciliation_insufficient_data",
    ]
    assert changed["item"]["fields"]["kind"] == "unclassified"
    assert draft.items(kind="unclassified") == {}
    assert hold["seq"] in draft.items(kind="operation")


async def test_a_later_edit_keeps_the_earlier_ones_and_null_clears_a_field(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    draft = imported(
        alice, extractor, {"current": alice.account()}, [payment(external_id="T-1")]
    )

    draft.change(1, edits={"amount": "12.50", "external_id": None})
    changed = draft.change(1, edits={"booked_on": "2026-11-11"})

    assert changed["item"]["edits"] == {
        "amount": "12.50",
        "external_id": None,
        "booked_on": "2026-11-11",
    }
    assert changed["revision"] == 3


async def test_every_field_can_be_edited_in_the_contracts_form(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    accounts = {"current": alice.account(), "savings": alice.account()}
    draft = imported(alice, extractor, accounts, [payment()])
    edits: Json = {
        "kind": "contract_terms",
        "type": None,
        "account_ref": "savings",
        "counter_account_ref": "current",
        "booked_on": "2026-11-01",
        "value_on": "2026-11-02",
        "document_date": "2026-11-03",
        "amount": "-1.10",
        "currency": "USD",
        "asset_hint": "XS0000000017",
        "quantity": "2",
        "price": "3.5",
        "direction": "in",
        "balance_role": "closing",
        "external_id": "X-1",
        "components": [{"component": "fee", "amount": "0.10", "currency": "USD"}],
        "terms": {
            "effective_on": "2026-11-01",
            "maturity_on": "2027-11-01",
            "rate": "12.50",
            "rate_unit": "percent_per_year",
            "compounding": "monthly",
            "top_ups": "Any time",
            "renewal": "none",
            "early_withdrawal": "allowed",
            "expected_payments": [
                {
                    "due_on": "2027-11-01",
                    "amount": "10",
                    "currency": "USD",
                    "kind": "interest",
                }
            ],
        },
    }

    changed = draft.change(1, edits=edits)

    assert changed["item"]["edits"] == edits
    assert changed["item"]["account"]["ref"] == "savings"
    assert changed["item"]["counter_account"]["ref"] == "current"
    assert draft.change(1, edits={"components": None})["item"]["edits"] == {
        **edits,
        "components": [],
    }


@pytest.mark.parametrize(
    ("edits", "refused"),
    [
        ({"amount": 12.5}, ("edits.amount", "invalid_decimal")),
        ({"amount": "1e3"}, ("edits.amount", "invalid_decimal")),
        ({"quantity": "0." + "0" * 18 + "1"}, ("edits.quantity", "scale_exceeded")),
        ({"booked_on": "2026-02-30"}, ("edits.booked_on", "invalid_date")),
        ({"currency": "ZZZ"}, ("edits.currency", "unknown_currency")),
        ({"currency": "gel"}, ("edits.currency", "string_pattern_mismatch")),
        ({"kind": None}, ("edits.kind", "literal_error")),
        ({"type": "gift"}, ("edits.type", "literal_error")),
        ({"terms": {"rate": "12345"}}, ("edits.terms.rate", "scale_exceeded")),
        (
            {"components": [{"component": "fee", "amount": "x", "currency": "GEL"}]},
            ("edits.components.0.amount", "invalid_decimal"),
        ),
        ({"description": "Mine"}, ("edits.description", "extra_forbidden")),
        ({"account_ref": "nowhere"}, ("edits.account_ref", "unknown_account_ref")),
        ({}, ("edits", "missing")),
    ],
    ids=[
        "a-number",
        "an-exponent",
        "too-precise",
        "no-calendar-date",
        "no-known-currency",
        "a-lower-case-currency",
        "no-kind",
        "no-known-type",
        "a-rate-too-large",
        "a-component",
        "a-field-of-the-extractor",
        "no-account-of-the-import",
        "nothing",
    ],
)
async def test_an_invalid_edit_is_refused_and_writes_nothing(
    api_uow: UnitOfWork,
    extractor: ControlledExtractor,
    alice: Owner,
    edits: Json,
    refused: tuple[str, str],
) -> None:
    draft = imported(alice, extractor, {"current": alice.account()}, [payment()])
    before = await stored(api_uow, draft)

    assert draft.refused(1, edits=edits) == [refused]

    assert await stored(api_uow, draft) == before


async def test_a_check_reads_each_citation_as_the_extractor_sent_it(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    """The stored excerpt of a fragment cited twice is its whole text, which would
    hide the invented one."""
    cited = [
        {
            "fields": ["type", "amount", "currency"],
            "fragment_refs": ["c1-1"],
            "excerpt": "row",
        },
        {
            "fields": ["booked_on", "direction"],
            "fragment_refs": ["c1-1"],
            "excerpt": "invented",
        },
    ]
    draft = imported(
        alice, extractor, {"current": alice.account()}, [payment(evidence=cited)]
    )
    [evidence] = draft.items()[1]["evidence"]
    assert evidence["excerpt"] == "row c1-1"

    changed = draft.change(1, edits={"direction": "out"})

    [issue] = [each for each in changed["item"]["issues"] if each["source"] == "api"][
        :1
    ]
    assert (issue["code"], issue["fields"]) == ("evidence_missing", ["booked_on"])


async def test_an_extractors_dispute_is_settled_by_the_value_the_owner_confirms(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    disputed = {"code": "ocr_correction_unconfirmed", "fields": ["amount"]}
    draft = imported(
        alice,
        extractor,
        {"current": alice.account()},
        [payment(extractor_issues=[disputed])],
    )
    assert "ocr_correction_unconfirmed" in codes(draft.items()[1])

    changed = draft.change(1, edits={"amount": "100"})

    assert "ocr_correction_unconfirmed" not in codes(changed["item"])


# The revision and the import's stage.


@pytest.mark.parametrize("expected", [1, 3], ids=["behind", "ahead"])
async def test_a_stale_revision_is_refused_with_the_current_one(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner, expected: int
) -> None:
    draft = imported(alice, extractor, {"current": alice.account()}, [payment()])
    draft.change(1, decision="create")
    before = await stored(api_uow, draft)

    response = draft.patch(
        1, expected_revision=expected, decision="skip", reason="Seen"
    )

    assert response.status_code == 409
    error = error_of(response)
    assert (error["reason"], error["current_revision"]) == ("stale_revision", 2)
    assert await stored(api_uow, draft) == before


async def test_one_change_raises_the_revision_once_however_much_it_does(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    draft = imported(
        alice, extractor, {"current": None}, [payment(currency=None), payment()]
    )

    changed = draft.change(
        1,
        expected_revision=1,
        edits={"currency": "GEL"},
        account_id=alice.account(),
        decision="create",
    )

    assert changed["revision"] == draft.revision() == 2
    assert changed["item"]["decision"]["decided_revision"] == 2


@pytest.mark.parametrize("stage", ["committed", "queued"])
async def test_an_import_in_another_stage_takes_no_change(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner, stage: str
) -> None:
    draft = imported(alice, extractor, {"current": alice.account()}, [payment()])
    async with api_uow.owner_transaction(alice.owner_id) as session:
        await session.execute(
            update(import_jobs)
            .where(import_jobs.c.id == UUID(draft.id))
            .values(stage=stage)
        )
    before = await stored(api_uow, draft)

    # Before the revision is even looked at.
    response = draft.patch(1, expected_revision=9, decision="create")

    assert response.status_code == 409
    assert error_of(response)["reason"] == "import_not_in_review"
    assert await stored(api_uow, draft) == before
    # Its items can still be read.
    assert list(draft.items()) == [1]


async def test_of_two_changes_of_one_revision_one_is_accepted(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    draft = imported(
        alice, extractor, {"current": alice.account()}, [payment(), payment()]
    )
    item_ids = [UUID(item["id"]) for item in draft.items().values()]

    async def change(
        item_id: UUID, expected: int, start: asyncio.Barrier
    ) -> int | StaleRevision:
        await start.wait()
        try:
            changed = await review.change_item(
                api_uow,
                alice.owner_id,
                UUID(draft.id),
                item_id,
                ItemChange(expected_revision=expected, decision="create"),
            )
        except StaleRevision as refused:
            return refused
        return changed.revision

    for revision in range(1, RACES + 1):
        start = asyncio.Barrier(2)
        outcomes = await asyncio.gather(
            *(change(item_id, revision, start) for item_id in item_ids)
        )

        [stale] = [each for each in outcomes if isinstance(each, StaleRevision)]
        assert stale.current_revision == revision + 1
        assert revision + 1 in outcomes
    assert draft.revision() == RACES + 1


# Listing.


async def test_the_items_are_listed_in_order_a_page_at_a_time(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    draft = imported(
        alice,
        extractor,
        {"current": alice.account()},
        [payment(), balance("opening", "1")],
        [payment(), payment(), balance("closing", "2")],
    )

    pages: list[list[int]] = []
    params: Json = {"limit": 2}
    while True:
        body = draft.get(**params).json()
        pages.append(seqs(body["items"]))
        if body["next_cursor"] is None:
            break
        params["cursor"] = body["next_cursor"]

    assert pages == [[1, 2], [3, 4], [5]]


async def test_the_items_are_filtered_by_kind_and_status(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    draft = imported(
        alice,
        extractor,
        {"current": alice.account()},
        [payment(), balance("opening", "1"), payment()],
    )
    draft.change(1, decision="create")
    draft.change(2, decision="create")

    assert list(draft.items(kind="operation")) == [1, 3]
    assert list(draft.items(status="decided")) == [1, 2]
    assert list(draft.items(kind="operation", status="pending")) == [3]
    [first] = draft.get(kind="operation", limit=1).json()["items"]
    page = draft.get(kind="operation", limit=1).json()
    rest = draft.get(kind="operation", limit=1, cursor=page["next_cursor"]).json()
    assert (first["seq"], seqs(rest["items"]), rest["next_cursor"]) == (1, [3], None)


@pytest.mark.parametrize(
    ("params", "path", "reason"),
    [
        ({"kind": "gift"}, "kind", "literal_error"),
        ({"status": "withheld"}, "status", "enum"),
        ({"cursor": "x"}, "cursor", "invalid_cursor"),
        ({"seq": 1}, "seq", "extra_forbidden"),
    ],
)
async def test_an_invalid_filter_is_refused(
    extractor: ControlledExtractor, alice: Owner, params: Json, path: str, reason: str
) -> None:
    draft = imported(alice, extractor, {"current": alice.account()}, [payment()])

    response = draft.get(**params)

    assert response.status_code == 422
    assert error_of(response)["fields"] == [{"path": path, "reason": reason}]


async def test_an_item_shows_all_there_is_to_decide_on(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    current = alice.account()
    recorded_payment = alice.paid(current)
    draft = imported(alice, extractor, {"current": current}, [payment()])

    item = draft.items()[1]

    assert item["fields"]["amount"] == "100"
    assert (item["status"], item["edits"], item["decision"]) == ("pending", {}, None)
    assert item["account"] == {
        "ref": "current",
        "label": "Account current",
        "account_id": current,
    }
    assert item["counter_account"] is None
    assert item["evidence"] == [
        {
            "fields": CITED,
            "excerpt": "row c1-1",
            "locator": "rows:c1-1",
            "page": None,
            "bbox": None,
            "sheet": None,
            "cell_range": None,
            "row_start": 1,
            "row_end": 1,
        }
    ]
    assert [(found["rule"], found["target_id"]) for found in item["candidates"]] == [
        ("same_amount", recorded_payment)
    ]
    assert codes(item) == ["reconciliation_insufficient_data"]


async def test_only_the_current_attempts_items_are_reviewed(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    draft = imported(alice, extractor, {"current": alice.account()}, [payment()])
    earlier = draft.id_of(1)
    async with api_uow.owner_transaction(alice.owner_id) as session:
        attempt = (await session.execute(select(import_attempts))).mappings().one()
        later = {**attempt, "id": new_id(), "attempt_no": 2}
        await session.execute(insert(import_attempts).values(later))
        await session.execute(
            update(import_jobs).values(current_attempt_id=later["id"])
        )

    response = alice.client.patch(
        f"{IMPORTS}/{draft.id}/items/{earlier}",
        json={"decision": "create"},
        headers=alice.headers,
    )

    assert draft.items() == {}
    assert response.status_code == 404


async def test_an_import_nobody_has_claimed_has_no_items(alice: Owner) -> None:
    uploaded = alice.client.post(
        IMPORTS, files={"file": ("a.csv", b"a,b")}, headers=alice.headers
    )
    waiting = Import(alice, uploaded.json()["import_id"])

    assert waiting.get().json() == {"items": [], "next_cursor": None}


@contextmanager
def after_the_first_items_query(
    engine: AsyncEngine, action: Callable[[], Awaitable[object]]
) -> Generator[None]:
    """Run ``action`` in its own transaction right after the list's read of the
    items. ``await_`` holds the list's transaction meanwhile."""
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
        if not ran and "FROM portled.draft_items" in statement:
            ran = True
            await_(action())

    event.listen(engine.sync_engine, "after_cursor_execute", run_once)
    try:
        yield
    finally:
        event.remove(engine.sync_engine, "after_cursor_execute", run_once)


async def test_the_list_shows_items_and_accounts_of_one_moment(
    api_engine: AsyncEngine,
    api_uow: UnitOfWork,
    extractor: ControlledExtractor,
    alice: Owner,
) -> None:
    """No item says its account is unmapped beside the account it is mapped to."""
    draft = imported(alice, extractor, {"current": None}, [payment()])
    item_id, current = UUID(draft.id_of(1)), UUID(alice.account())

    async def map_the_account() -> None:
        await review.change_item(
            api_uow,
            alice.owner_id,
            UUID(draft.id),
            item_id,
            ItemChange(account_id=current),
        )

    with after_the_first_items_query(api_engine, map_the_account):
        [item], refs = await review.list_items(
            api_uow, alice.owner_id, UUID(draft.id), ItemFilters(), None
        )

    assert "account_unmapped" in [issue["code"] for issue in item.issues]
    assert refs["current"].account_id is None
    assert draft.items()[1]["account"]["account_id"] == str(current)


# Other owners.


async def test_boris_gets_404_for_alices_import_and_items(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner, boris: Owner
) -> None:
    draft = imported(alice, extractor, {"current": alice.account()}, [payment()])
    item_id = draft.id_of(1)
    own = imported(boris, extractor, {"current": boris.account()}, [payment()])
    before = await stored(api_uow, draft)

    def change(import_id: str, item: str) -> int:
        return boris.client.patch(
            f"{IMPORTS}/{import_id}/items/{item}",
            json={"decision": "create"},
            headers=boris.headers,
        ).status_code

    assert Import(boris, draft.id).get().status_code == 404
    assert change(draft.id, item_id) == 404
    assert change(own.id, item_id) == 404
    assert change(own.id, str(new_id())) == 404
    assert await stored(api_uow, draft) == before


async def test_what_a_change_names_of_another_owner_is_not_found(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner, boris: Owner
) -> None:
    theirs = alice.account()
    foreign_payment = alice.paid(theirs)
    foreign = imported(alice, extractor, {"savings": theirs}, [receipt()])
    current = boris.account()
    draft = imported(boris, extractor, {"current": current}, [sending()])
    before = await stored(api_uow, draft)

    for change in (
        {"account_id": theirs},
        {"edits": {"counter_account_id": theirs}},
        {"decision": "link", "target_id": foreign_payment},
        {"decision": "create", "with_item_id": foreign.id_of(1)},
    ):
        response = draft.patch(1, **change)
        assert response.status_code == 404, change
        assert error_of(response)["reason"] == "not_found"

    assert await stored(api_uow, draft) == before


# Mapping an account.


async def test_a_mapping_applies_to_every_item_of_the_ref_and_lists_them(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    draft = imported(
        alice,
        extractor,
        {"current": None, "savings": None},
        [payment(), payment(account_ref="savings")],
        [payment(amount="7"), sending(account_ref="savings", amount="9")],
        [payment(account_ref="savings", counter_account_ref="current", amount="3")],
    )
    current = alice.account()
    before = draft.items()
    assert all("account_unmapped" in codes(item) for item in before.values())

    changed = draft.change(1, account_id=current)

    after = draft.items()
    assert changed["revision"] == 2
    assert "account_unmapped" not in codes(changed["item"])
    assert changed["item"]["account"]["account_id"] == current
    # The last names the account on its other side.
    assert changed["affected"] == [after[3], after[5]]
    assert "account_unmapped" not in codes(after[3])
    assert after[5]["counter_account"]["account_id"] == current
    assert {seq: after[seq] for seq in (2, 4)} == {seq: before[seq] for seq in (2, 4)}
    assert await reevaluated(api_uow, draft) == set()


async def test_a_mapping_finds_the_accounts_records(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    current = alice.account()
    recorded_payment = alice.paid(current)
    draft = imported(alice, extractor, {"current": None}, [payment()])
    assert draft.items()[1]["candidates"] == []

    changed = draft.change(1, account_id=current)

    assert [each["target_id"] for each in changed["item"]["candidates"]] == [
        recorded_payment
    ]
    assert changed["item"]["proposal"] is None


async def test_an_item_without_an_account_joins_the_documents_account(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    """So the section reconciles with it, as one account's rows."""
    current = alice.account()
    draft = imported(
        alice,
        extractor,
        {"current": current},
        [
            balance("opening", "500"),
            payment(section_ref="s1", account_ref=None),
            balance("closing", "400"),
        ],
    )
    assert "account_unmapped" in codes(draft.items()[2])

    changed = draft.change(2, account_id=current)

    assert changed["item"]["account"]["ref"] == "current"
    assert changed["item"]["fields"]["account_ref"] is None
    assert codes(changed["item"]) == []
    assert [codes(item) for item in changed["affected"]] == [[], []]


async def test_items_without_an_account_get_one_the_document_never_names(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    draft = imported(
        alice, extractor, {}, [payment(account_ref=None), payment(account_ref=None)]
    )
    current, savings = alice.account(), alice.account()

    first = draft.change(1, account_id=current)["item"]
    second = draft.change(2, account_id=current)["item"]
    # The second belongs elsewhere after all: it leaves the account it shared.
    moved = draft.change(2, edits={"account_ref": None}, account_id=savings)

    assert first["account"] == {
        "ref": first["edits"]["account_ref"],
        "label": None,
        "account_id": current,
    }
    assert second["account"] == first["account"]
    assert moved["item"]["account"]["account_id"] == savings
    assert draft.items()[1]["account"]["account_id"] == current


async def test_an_account_the_document_does_not_list_can_be_mapped(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    draft = imported(alice, extractor, {}, [payment(), payment()])
    current = alice.account()
    assert draft.items()[1]["account"] == {
        "ref": "current",
        "label": None,
        "account_id": None,
    }

    changed = draft.change(1, account_id=current)

    [other] = changed["affected"]
    assert other["account"]["account_id"] == current


async def test_the_items_own_account_refs_can_be_sent_back(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    """The document's list of accounts lacks both, and sending an extracted value
    again confirms it."""
    draft = imported(
        alice, extractor, {}, [sending(counter_account_ref="savings"), payment()]
    )
    own = {"account_ref": "current", "counter_account_ref": "savings"}

    assert draft.change(1, edits=own)["item"]["edits"] == own
    # It is the other item's word, not this one's.
    assert draft.refused(2, edits={"counter_account_ref": "savings"}) == [
        ("edits.counter_account_ref", "unknown_account_ref")
    ]


async def test_a_mapping_that_changes_nothing_affects_no_other_item(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    current = alice.account()
    draft = imported(alice, extractor, {"current": current}, [payment(), payment()])

    assert draft.change(1, account_id=current)["affected"] == []


async def test_a_sending_gets_the_owners_other_account_the_document_never_names(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    draft = imported(alice, extractor, {"current": alice.account()}, [sending()])
    savings = alice.account()
    assert draft.items()[1]["proposal"] is None

    changed = draft.change(1, edits={"counter_account_id": savings})

    assert changed["item"]["counter_account"]["account_id"] == savings
    assert changed["item"]["proposal"]["decision"] == "create"
    assert draft.refused(
        1, edits={"counter_account_id": savings, "counter_account_ref": "current"}
    ) == [("edits.counter_account_ref", "not_applicable")]


# Decisions.


def decision_of(item: Json) -> Json:
    """The parts of the item's decision that are set."""
    decision: Json = item["decision"]
    return {name: value for name, value in decision.items() if value}


async def test_an_item_is_created_linked_or_skipped(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    current = alice.account()
    paid = alice.paid(current)
    draft = imported(
        alice, extractor, {"current": current}, [payment(), payment(amount="7")]
    )

    created_anyway = draft.change(1, decision="create")["item"]
    linked = draft.change(1, decision="link", target_id=paid)["item"]
    skipped = draft.change(1, decision="skip", reason=" Seen before ")["item"]

    # It has a candidate, which the owner may overrule.
    assert decision_of(created_anyway) == {"decision": "create", "decided_revision": 2}
    assert decision_of(linked) == {
        "decision": "link",
        "target_id": paid,
        "decided_revision": 3,
    }
    assert decision_of(skipped) == {
        "decision": "skip",
        "reason": "Seen before",
        "decided_revision": 4,
    }
    assert skipped["status"] == "decided"
    assert skipped["proposal"] is None


@pytest.mark.parametrize(
    ("change", "refused"),
    [
        ({}, [("", "missing")]),
        ({"expected_revision": 1}, [("", "missing")]),
        ({"decision": "link"}, [("target_id", "missing")]),
        ({"decision": "skip"}, [("reason", "missing")]),
        ({"decision": "skip", "reason": "  "}, [("reason", "string_too_short")]),
        ({"decision": None}, [("decision", "literal_error")]),
        (
            {"decision": "create", "target_id": str(new_id()), "reason": "No"},
            [("target_id", "not_applicable"), ("reason", "not_applicable")],
        ),
        (
            {
                "decision": "link",
                "target_id": str(new_id()),
                "with_item_id": str(new_id()),
            },
            [("with_item_id", "not_applicable")],
        ),
        ({"with_item_id": None}, [("with_item_id", "not_applicable")]),
        ({"adopt_as_opening": True}, [("adopt_as_opening", "not_applicable")]),
        (
            {"decision": "create", "adopt_as_opening": True},
            [("adopt_as_opening", "not_applicable")],
        ),
    ],
)
async def test_a_change_that_makes_no_sense_is_refused(
    api_uow: UnitOfWork,
    extractor: ControlledExtractor,
    alice: Owner,
    change: Json,
    refused: list[tuple[str, str]],
) -> None:
    draft = imported(alice, extractor, {"current": alice.account()}, [payment()])
    before = await stored(api_uow, draft)

    assert draft.refused(1, **change) == refused

    assert await stored(api_uow, draft) == before


async def test_what_no_operation_can_post_is_not_created(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    unclear = payment(kind="unclassified", type=None, reason="An unclear row")
    draft = imported(
        alice,
        extractor,
        {"current": alice.account(), "savings": alice.account()},
        [unclear, payment(type="fx"), receipt(amount="7")],
    )

    assert draft.refused(1, decision="create") == [("decision", "not_classified")]
    assert draft.refused(2, decision="create") == [("with_item_id", "missing")]
    assert draft.refused(3, decision="create") == [("with_item_id", "missing")]
    # The owner says what it is in the same change.
    classified = {"kind": "operation", "type": "fee"}
    assert draft.change(1, edits=classified, decision="create")["revision"] == 2


async def test_a_created_balance_may_be_adopted_as_the_opening(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    draft = imported(
        alice, extractor, {"current": alice.account()}, [balance("opening", "500")]
    )

    adopted = draft.change(1, decision="create", adopt_as_opening=True)["item"]
    plain = draft.change(1, decision="create")["item"]

    assert adopted["decision"]["adopt_as_opening"] is True
    assert plain["decision"]["adopt_as_opening"] is False


async def test_a_link_takes_an_active_record_of_the_items_kind(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    current = alice.account()
    paid, voided = alice.paid(current), alice.paid(current, "70")
    correction = alice.client.post(
        f"{OPERATIONS}/{voided}/corrections",
        json={"expected_revision": 1, "reason": "A mistake", "void": True},
        headers=alice.headers,
    )
    assert correction.status_code == 201, correction.text

    def observed(**changes: object) -> str:
        return alice.created(
            SNAPSHOTS,
            {
                "account_id": current,
                "asset_id": alice.gel(),
                "observed_on": "2026-11-20",
                "quantity": "500",
                "purpose": "statement",
                "source": "Bank A statement",
                **changes,
            },
        )

    superseded = observed()
    active = observed(supersedes_id=superseded, reason="A typo")
    deposit = alice.created(
        ACCOUNTS,
        {
            "kind": "term_deposit",
            "label": "Deposit",
            "tracking_mode": "ledger",
            "institution_id": alice.bank,
            "currencies": ["GEL"],
        },
    )
    terms = {
        "effective_on": "2026-11-01",
        "rate": "12.00",
        "rate_unit": "percent_per_year",
    }
    stated = alice.client.patch(
        f"{ACCOUNTS}/{deposit}", json={"terms": terms}, headers=alice.headers
    )
    assert stated.status_code == 200, stated.text
    async with api_uow.owner_transaction(alice.owner_id) as session:
        terms_id = str((await session.scalars(select(deposit_terms.c.id))).one())
    draft = imported(
        alice,
        extractor,
        {"current": current},
        [
            payment(),
            balance("closing", "500"),
            payment(kind="contract_terms", type=None, terms={"rate": "12.00"}),
        ],
    )

    def link(seq: int, target: str) -> httpx2.Response:
        return draft.patch(seq, decision="link", target_id=target)

    assert link(1, active).status_code == 404
    assert link(2, paid).status_code == 404
    assert link(3, paid).status_code == 404
    for seq, target in ((1, voided), (2, superseded)):
        assert error_of(link(seq, target))["fields"] == [
            {"path": "target_id", "reason": "not_active"}
        ]
    for seq, target in ((1, paid), (2, active), (3, terms_id)):
        assert link(seq, target).status_code == 200


async def test_a_record_is_linked_by_one_item_and_its_rival_loses_the_proposal(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    current = alice.account()
    paid = alice.paid(current)
    await record_source(api_uow, alice.owner_id, paid, current, "T-1")
    draft = imported(
        alice,
        extractor,
        {"current": current},
        [payment(external_id="T-1"), payment(amount="98")],
    )
    assert draft.items()[1]["proposal"]["target_id"] == paid

    linked = draft.change(2, decision="link", target_id=paid)

    [rival] = linked["affected"]
    assert (rival["seq"], rival["proposal"]) == (1, None)
    before = await stored(api_uow, draft)
    refused = draft.patch(1, decision="link", target_id=paid)
    assert refused.status_code == 409
    assert error_of(refused)["reason"] == "candidate_already_linked"
    assert await stored(api_uow, draft) == before
    assert await reevaluated(api_uow, draft) == set()
    # Skipping the other gives the record back.
    [freed] = draft.change(2, decision="skip", reason="Not mine")["affected"]
    assert freed["proposal"]["target_id"] == paid


async def test_an_item_that_ends_as_it_was_is_not_listed_as_affected(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    """The edit alone would make the two claim one record, and the skip ends it."""
    current = alice.account()
    paid = alice.paid(current)
    await record_source(api_uow, alice.owner_id, paid, current, "T-1")
    draft = imported(
        alice, extractor, {"current": current}, [payment(), payment(external_id="T-1")]
    )
    before = draft.items()[2]
    assert before["proposal"]["target_id"] == paid

    changed = draft.change(
        1, edits={"external_id": "T-1"}, decision="skip", reason="Printed twice"
    )

    assert changed["affected"] == []
    assert draft.items()[2] == before
    assert await reevaluated(api_uow, draft) == set()


async def test_a_re_uploaded_payment_edited_to_a_balance_is_not_proposed_its_record(
    api_uow: UnitOfWork, extractor: ControlledExtractor, alice: Owner
) -> None:
    current = alice.account()
    paid = alice.paid(current)
    rows = [payment(counter_account_ref=None)]
    first = imported(alice, extractor, {"current": current}, rows, content=b"again")
    await commit_by_hand(api_uow, alice.owner_id, first.id, {1: paid})
    draft = imported(alice, extractor, {"current": current}, rows, content=b"again")
    assert draft.items()[1]["proposal"]["target_id"] == paid

    edited = draft.change(1, edits={"kind": "balance_snapshot", "type": None})["item"]

    assert edited["proposal"] is None
    assert [(each["rule"], each["target_id"]) for each in edited["candidates"]] == [
        ("reupload", paid)
    ]
    assert draft.patch(1, decision="link", target_id=paid).status_code == 404


# Joined pairs.


@pytest.fixture
def accounts(alice: Owner) -> dict[str, str | None]:
    return {"current": alice.account(), "savings": alice.account()}


def partners(draft: Import) -> dict[int, int]:
    """Each decided item's partner, by ``seq``."""
    items = draft.items()
    seq_of = {item["id"]: seq for seq, item in items.items()}
    return {
        seq: seq_of[item["decision"]["with_item_id"]]
        for seq, item in items.items()
        if item["decision"] is not None and item["decision"]["with_item_id"]
    }


@pytest.mark.parametrize("seq", [1, 2])
async def test_a_decision_on_either_leg_is_the_pairs(
    api_uow: UnitOfWork,
    extractor: ControlledExtractor,
    alice: Owner,
    accounts: dict[str, str | None],
    seq: int,
) -> None:
    draft = imported(
        alice,
        extractor,
        accounts,
        [sending(external_id="TR"), receipt(external_id="TR")],
    )
    transfer = alice.sent(
        accounts["current"] or "", accounts["savings"] or "", "2026-11-10"
    )

    pair = draft.change(seq, decision="create")

    [other] = pair["affected"]
    assert (pair["item"]["seq"], other["seq"]) == (seq, 3 - seq)
    assert partners(draft) == {1: 2, 2: 1}
    # The two legs of one pair link one record together, which is no conflict.
    linked = draft.change(3 - seq, decision="link", target_id=transfer)
    assert [
        each["decision"]["target_id"] for each in (linked["item"], *linked["affected"])
    ] == [transfer, transfer]
    draft.change(seq, decision="skip", reason="Seen")
    assert [item["decision"]["decision"] for item in draft.items().values()] == [
        "skip",
        "skip",
    ]
    assert await reevaluated(api_uow, draft) == set()


async def test_the_owner_chooses_between_two_joins_and_changes_the_choice(
    api_uow: UnitOfWork,
    extractor: ControlledExtractor,
    alice: Owner,
    accounts: dict[str, str | None],
) -> None:
    draft = imported(alice, extractor, accounts, [sending(), receipt(), receipt()])
    ids = {seq: item["id"] for seq, item in draft.items().items()}
    assert [each["item_id"] for each in draft.items()[1]["candidates"]] == [
        ids[2],
        ids[3],
    ]

    chosen = draft.change(1, decision="create", with_item_id=ids[2])

    assert seqs(chosen["affected"]) == [2, 3]
    assert partners(draft) == {1: 2, 2: 1}
    assert draft.items()[3]["candidates"] == []

    changed = draft.change(1, decision="create", with_item_id=ids[3])

    assert seqs(changed["affected"]) == [2, 3]
    assert partners(draft) == {1: 3, 3: 1}
    freed = draft.items()[2]
    assert (freed["status"], freed["decision"]) == ("pending", None)
    assert await reevaluated(api_uow, draft) == set()


async def test_a_leg_can_be_decided_apart_from_the_one_it_is_joined_to(
    extractor: ControlledExtractor, alice: Owner, accounts: dict[str, str | None]
) -> None:
    draft = imported(
        alice,
        extractor,
        accounts,
        [sending(external_id="TR"), receipt(external_id="TR")],
    )
    draft.change(1, decision="create")

    parted = draft.change(1, decision="skip", reason="Not mine", with_item_id=None)

    [former] = parted["affected"]
    assert former["decision"] is None
    assert partners(draft) == {}


async def test_a_leg_linked_alone_keeps_the_record_its_pair_was_linked_to(
    api_uow: UnitOfWork,
    extractor: ControlledExtractor,
    alice: Owner,
    accounts: dict[str, str | None],
) -> None:
    """The partner that the change releases is no rival for the record."""
    draft = imported(alice, extractor, accounts, [sending(), receipt(), receipt()])
    transfer = alice.sent(
        accounts["current"] or "", accounts["savings"] or "", "2026-11-10"
    )
    draft.change(1, decision="create", with_item_id=draft.id_of(2))
    draft.change(1, decision="link", target_id=transfer)

    alone = draft.change(1, decision="link", target_id=transfer, with_item_id=None)

    assert alone["item"]["decision"]["target_id"] == transfer
    assert partners(draft) == {}
    [released] = [item for item in alone["affected"] if item["seq"] == 2]
    assert (released["status"], released["decision"]) == ("pending", None)
    # Joined to another leg, the new pair links it as well.
    draft.change(1, decision="create", with_item_id=draft.id_of(3))
    draft.change(3, decision="link", target_id=transfer)
    assert partners(draft) == {1: 3, 3: 1}
    assert await reevaluated(api_uow, draft) == set()


async def test_a_smaller_receipt_is_joined_and_a_larger_one_is_not(
    extractor: ControlledExtractor, alice: Owner, accounts: dict[str, str | None]
) -> None:
    """The difference was taken on the way."""
    named = {"counter_account_ref": "savings"}, {"counter_account_ref": "current"}
    draft = imported(
        alice,
        extractor,
        accounts,
        [sending(**named[0]), receipt(amount="98", **named[1]), receipt(amount="101")],
    )
    less, more = draft.id_of(2), draft.id_of(3)

    assert draft.refused(1, decision="create", with_item_id=more) == [
        ("with_item_id", "not_joinable")
    ]
    assert draft.refused(1, decision="create", with_item_id=draft.id_of(1)) == [
        ("with_item_id", "not_joinable")
    ]
    draft.change(1, decision="create", with_item_id=less)
    assert partners(draft) == {1: 2, 2: 1}


async def test_a_cash_in_edited_to_a_transfer_is_joined_to_its_sending(
    api_uow: UnitOfWork,
    extractor: ControlledExtractor,
    alice: Owner,
    accounts: dict[str, str | None],
) -> None:
    draft = imported(
        alice,
        extractor,
        accounts,
        [
            sending(counter_account_ref="savings"),
            payment(
                type="cash_in",
                direction="in",
                account_ref="savings",
                counter_account_ref="current",
            ),
        ],
    )
    before = draft.items()
    assert [before[seq]["proposal"] for seq in (1, 2)] == [None, None]
    assert before[1]["candidates"][0]["rule"] == "other_leg"

    changed = draft.change(2, edits={"type": "transfer"})

    assert changed["item"]["proposal"]["with_item_id"] == before[1]["id"]
    [other] = changed["affected"]
    assert other["proposal"]["with_item_id"] == before[2]["id"]
    # The proposal joined them, so a decision on one is the pair's.
    draft.change(1, decision="create")
    assert partners(draft) == {1: 2, 2: 1}
    assert await reevaluated(api_uow, draft) == set()


async def test_an_edit_and_a_decision_in_one_change_decide_the_pair_it_makes(
    extractor: ControlledExtractor, alice: Owner, accounts: dict[str, str | None]
) -> None:
    incoming = payment(
        type="cash_in",
        direction="in",
        account_ref="savings",
        counter_account_ref="current",
    )
    draft = imported(
        alice, extractor, accounts, [sending(counter_account_ref="savings"), incoming]
    )

    draft.change(2, edits={"type": "transfer"}, decision="create")

    assert partners(draft) == {1: 2, 2: 1}


async def test_a_change_that_parts_a_pair_clears_its_decision(
    api_uow: UnitOfWork,
    extractor: ControlledExtractor,
    alice: Owner,
    accounts: dict[str, str | None],
) -> None:
    draft = imported(
        alice, extractor, accounts, [sending(), receipt(), payment(amount="7")]
    )
    draft.change(1, decision="create", with_item_id=draft.id_of(2))
    draft.change(3, decision="create")

    kept = draft.change(1, edits={"value_on": "2026-11-10"})
    assert kept["affected"] == []
    assert partners(draft) == {1: 2, 2: 1}

    # Both legs are at one account now.
    parted = draft.change(2, account_id=accounts["current"])

    assert parted["item"]["decision"] is None
    assert parted["affected"][0]["decision"] is None
    assert draft.items()[3]["status"] == "decided"
    assert await reevaluated(api_uow, draft) == set()


async def test_a_link_is_cleared_when_the_item_states_another_kind_of_record(
    extractor: ControlledExtractor, alice: Owner
) -> None:
    current = alice.account()
    draft = imported(alice, extractor, {"current": current}, [payment()])
    draft.change(1, decision="link", target_id=alice.paid(current))

    kept = draft.change(1, edits={"amount": "99"})["item"]
    cleared = draft.change(1, edits={"kind": "balance_snapshot"})["item"]

    assert kept["decision"]["decision"] == "link"
    assert (cleared["status"], cleared["decision"]) == ("pending", None)


async def test_no_text_of_a_review_reaches_the_logs(
    extractor: ControlledExtractor, alice: Owner, caplog: pytest.LogCaptureFixture
) -> None:
    draft = imported(alice, extractor, {"current": alice.account()}, [payment()])
    caplog.set_level(logging.DEBUG)

    draft.change(
        1, edits={"external_id": "secret-id"}, decision="skip", reason="secret-reason"
    )
    draft.refused(1, edits={"amount": "secret-amount"})

    assert "secret" not in caplog.text
    assert all("secret" not in str(vars(record)) for record in caplog.records)

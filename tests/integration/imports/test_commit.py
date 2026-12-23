"""An import's commit (docs/import-pipeline.md#commit) under the runtime role: each
kind of record, each refusal, and what a refusal leaves. The rules on one item are
unit tests' (tests/unit/imports/test_commit_rules.py)."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from src.catalog.tables import deposit_expected_payments, deposit_terms
from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork
from src.imports.tables import evidence_links, evidence_refs
from src.ledger.tables import (
    balance_snapshots,
    idempotency_keys,
    movements,
    operation_revisions,
    operation_sources,
    operations,
)
from support.controlled_extractor import ControlledExtractor
from support.drafts import (
    IMPORTS,
    committed,
    import_items,
    record_source,
    send_commit,
)

if TYPE_CHECKING:
    from conftest import IdentityProvider

pytestmark = pytest.mark.usefixtures("empty_queue")

ACCOUNTS = "/api/v1/accounts"
INSTITUTIONS = "/api/v1/institutions"
ASSETS = "/api/v1/assets"
OPERATIONS = "/api/v1/operations"
SNAPSHOTS = "/api/v1/balance-snapshots"
POSITIONS = "/api/v1/positions"
ME = "/api/v1/auth/me"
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
    extractor: ControlledExtractor
    headers: dict[str, str]
    owner_id: OwnerId
    bank: str

    def created(self, path: str, body: Json) -> str:
        return created(self.client.post(path, json=body, headers=self.headers))

    def account(self, kind: str = "bank", **fields: object) -> str:
        body = {
            "kind": kind,
            "label": f"{kind} {new_id()}",
            "tracking_mode": "ledger",
            "institution_id": self.bank,
            "currencies": ["GEL"],
            "opened_on": "2026-11-01",
            **fields,
        }
        return self.created(ACCOUNTS, body)

    def asset(self, identifier: str) -> str:
        found = self.client.get(
            ASSETS, params={"identifier": identifier}, headers=self.headers
        )
        return str(found.json()[0]["id"])

    def post(self, **operation: object) -> str:
        return self.created(OPERATIONS, operation)

    def imports(
        self,
        accounts: Mapping[str, str],
        *items: Json,
        content: bytes | None = None,
    ) -> str:
        return import_items(
            self.client, self.extractor, self.headers, accounts, items, content
        )

    def items(self, job: str) -> list[Json]:
        found = self.client.get(
            f"{IMPORTS}/{job}/items", params={"limit": 200}, headers=self.headers
        )
        listed: list[Json] = found.json()["items"]
        return listed

    def decide(self, job: str, seq: int, **change: object) -> Json:
        item = self.items(job)[seq - 1]
        response = self.client.patch(
            f"{IMPORTS}/{job}/items/{item['id']}", json=change, headers=self.headers
        )
        assert response.status_code == 200, response.text
        body: Json = response.json()
        return body

    def commit(self, job: str) -> Json:
        return committed(self.client, self.headers, job)

    def refused(self, job: str) -> tuple[int, Json]:
        response = send_commit(self.client, self.headers, job, key="commit")
        assert response.is_error, response.text
        error: Json = response.json()["error"]
        return response.status_code, error

    def refused_fields(self, job: str) -> list[tuple[int, str, str]]:
        """Each refused field as its item's ``seq``, its name and the reason."""
        status, error = self.refused(job)
        assert (status, error["reason"]) == (422, "validation_error"), error
        seqs = {item["id"]: item["seq"] for item in self.items(job)}
        fields: list[tuple[int, str, str]] = []
        for refused in error["fields"]:
            root, item_id, name = refused["path"].split(".", 2)
            assert root == "items"
            fields.append((seqs[item_id], name, refused["reason"]))
        return fields

    def imported(self, job: str) -> Json:
        found: Json = self.client.get(f"{IMPORTS}/{job}", headers=self.headers).json()
        return found

    def operation(self, operation_id: str) -> Json:
        found = self.client.get(f"{OPERATIONS}/{operation_id}", headers=self.headers)
        assert found.status_code == 200, found.text
        operation: Json = found.json()
        return operation

    def balance(self, account: str, asset: str, on: str = "2026-11-30") -> Decimal:
        found = self.client.get(
            POSITIONS,
            params={"account_id": account, "asset_id": asset, "as_of": on},
            headers=self.headers,
        )
        [position] = found.json()["positions"]
        return Decimal(position["quantity"])


@pytest.fixture
def alice(client: TestClient, identity_provider: IdentityProvider) -> Owner:
    headers = identity_provider.bearer("alice")
    bank = created(
        client.post(
            INSTITUTIONS,
            json={"name": "Bank A", "type": "bank", "country": "GE"},
            headers=headers,
        )
    )
    owner_id = OwnerId(UUID(client.get(ME, headers=headers).json()["id"]))
    extractor = ControlledExtractor(client, identity_provider.service_token())
    return Owner(client, extractor, headers, owner_id, bank)


def payment(amount: str = "100", **fields: object) -> Json:
    """A payment from the current account, unless ``fields`` say otherwise."""
    return {
        "kind": "operation",
        "type": "cash_out",
        "account_ref": "current",
        "booked_on": "2026-11-10",
        "amount": amount,
        "currency": "GEL",
        "direction": "out",
        **fields,
    }


def credit(amount: str = "100", **fields: object) -> Json:
    return payment(amount, **{"type": "cash_in", "direction": "in", **fields})


def balance(amount: str, role: str | None = "closing", **fields: object) -> Json:
    given: Json = {"type": None, "direction": None, "balance_role": role, **fields}
    return payment(amount, kind="balance_snapshot", **given)


def terms(**fields: object) -> Json:
    stated = {
        "effective_on": "2026-11-02",
        "rate": "4.25",
        "rate_unit": "percent_per_year",
        **fields,
    }
    return {
        "kind": "contract_terms",
        "account_ref": "current",
        "booked_on": "2026-11-02",
        "terms": stated,
    }


async def rows(uow: UnitOfWork, owner: Owner) -> dict[str, int]:
    """What the owner has of everything a commit could write."""
    async with uow.owner_transaction(owner.owner_id) as session:
        return {
            table.name: (
                await session.execute(select(func.count()).select_from(table))
            ).scalar_one()
            for table in (
                operations,
                movements,
                balance_snapshots,
                deposit_terms,
                operation_sources,
                evidence_links,
                idempotency_keys,
            )
        }


# Each kind of record.


async def test_each_operation_records_the_import_it_came_from(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    current = alice.account()
    by_hand = alice.post(
        type="cash_in",
        account_id=current,
        currency="GEL",
        quantity="500",
        booked_on="2026-11-02",
    )
    job = alice.imports(
        {"current": current}, payment(document_date="2026-11-30"), credit("7")
    )

    result = alice.commit(job)

    posted = result["operation_ids"]
    assert result == {
        "created": 2,
        "linked": 0,
        "skipped": 0,
        "operation_ids": posted,
        "snapshot_ids": [],
        "terms_ids": [],
    }
    async with api_uow.owner_transaction(alice.owner_id) as session:
        found = await session.execute(
            select(
                operation_revisions.c.operation_id,
                operation_revisions.c.type,
                operation_revisions.c.source_kind,
                operation_revisions.c.import_job_id,
                operation_revisions.c.document_date,
            )
        )
        sources = {str(row.operation_id): tuple(row)[1:] for row in found}
    # In the order they were posted: a day's credits come before its debits.
    assert [sources[each] for each in posted] == [
        ("cash_in", "import", UUID(job), None),
        ("cash_out", "import", UUID(job), date(2026, 11, 30)),
    ]
    assert sources[by_hand] == ("cash_in", "manual", None, None)
    assert alice.operation(by_hand)["evidence"] == []


async def test_a_balance_is_a_checkpoint_with_its_evidence(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    current = alice.account()
    job = alice.imports(
        {"current": current},
        balance("0", "opening", booked_on="2026-11-10"),
        credit("70"),
        balance("70", booked_on="2026-11-30", document_date="2026-11-30"),
    )

    result = alice.commit(job)

    listed = alice.client.get(SNAPSHOTS, headers=alice.headers).json()
    assert [found["id"] for found in listed] == result["snapshot_ids"]
    # The balance at the start of a day is the one at the end of the day before.
    assert [
        (found["observed_on"], found["purpose"], found["source"]) for found in listed
    ] == [
        ("2026-11-09", "statement", "statement.csv"),
        ("2026-11-30", "statement", "statement.csv"),
    ]
    assert [found["reconciliation"]["difference"] for found in listed] == [
        "0.000000000000000000"
    ] * 2
    [evidence] = listed[1]["evidence"]
    assert (evidence["import_id"], evidence["locator"], evidence["excerpt"]) == (
        job,
        "rows:3",
        "row 3",
    )
    assert evidence["file_url"] == f"{IMPORTS}/{job}/file"
    async with api_uow.owner_transaction(alice.owner_id) as session:
        sources = await session.execute(
            select(
                balance_snapshots.c.source_kind, balance_snapshots.c.import_job_id
            ).distinct()
        )
        assert [tuple(row) for row in sources] == [("import", UUID(job))]


async def test_contract_terms_name_their_import_until_they_are_changed_by_hand(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    deposit = alice.account("term_deposit")
    payments = [
        {
            "due_on": "2027-11-02",
            "amount": "80",
            "currency": "GEL",
            "kind": "interest",
        }
    ]
    job = alice.imports(
        {"current": deposit},
        terms(top_ups="in the first 30 days", expected_payments=payments),
    )

    async def sources() -> tuple[str, str]:
        async with api_uow.owner_transaction(alice.owner_id) as session:
            kind = await session.scalar(select(deposit_terms.c.source_kind))
            source = await session.scalar(select(deposit_expected_payments.c.source))
            return str(kind), str(source)

    result = alice.commit(job)
    imported = await sources()

    async with api_uow.owner_transaction(alice.owner_id) as session:
        ids = [str(each) for each in await session.scalars(select(deposit_terms.c.id))]
        [linked] = await session.scalars(select(evidence_links.c.deposit_terms_id))
    assert result["terms_ids"] == ids == [str(linked)]
    account = alice.client.get(f"{ACCOUNTS}/{deposit}", headers=alice.headers).json()
    in_effect = account["terms"]
    assert (in_effect["top_ups"], in_effect["notes"]) == (None, "in the first 30 days")
    assert imported == ("import", job)
    changed = alice.client.patch(
        f"{ACCOUNTS}/{deposit}", json={"terms": in_effect}, headers=alice.headers
    )
    assert changed.status_code == 200, changed.text
    assert await sources() == ("manual", "manual")
    # Nothing in a contract's terms moves money.
    assert (await rows(api_uow, alice))["operations"] == 0


async def test_a_smaller_receipt_is_one_transfer_with_a_fee_and_both_rows(
    alice: Owner,
) -> None:
    current = alice.account(allow_negative=True)
    savings = alice.account()
    job = alice.imports(
        {"current": current, "savings": savings},
        payment(type="transfer", counter_account_ref="savings"),
        credit(
            "98",
            type="transfer",
            account_ref="savings",
            counter_account_ref="current",
            booked_on="2026-11-11",
        ),
    )
    alice.decide(job, 1, decision="create", with_item_id=alice.items(job)[1]["id"])

    result = alice.commit(job)

    assert (result["created"], len(result["operation_ids"])) == (2, 1)
    transfer = alice.operation(result["operation_ids"][0])
    assert [
        (leg["role"], Decimal(leg["quantity"])) for leg in transfer["movements"]
    ] == [
        ("transfer_out", Decimal(-98)),
        ("transit_in", Decimal(98)),
        ("transit_out", Decimal(-98)),
        ("transfer_in", Decimal(98)),
        ("fee", Decimal(-2)),
    ]
    assert [each["locator"] for each in transfer["evidence"]] == ["rows:1", "rows:2"]
    gel = alice.asset("GEL")
    assert alice.balance(current, gel) == -100
    assert alice.balance(savings, gel) == 98


async def test_a_currency_nobody_used_yet_gets_its_asset(alice: Owner) -> None:
    current = alice.account(currencies=[])
    job = alice.imports(
        {"current": current}, credit(currency="USD"), credit("7", currency="GEL")
    )

    alice.commit(job)

    assert alice.balance(current, alice.asset("USD")) == 100
    assert alice.balance(current, alice.asset("GEL")) == 7


async def test_a_currency_that_only_values_moved_units_gets_no_asset(
    alice: Owner, share: str
) -> None:
    refs = {name: alice.account(allow_negative=True) for name in ("a", "b")}
    bought(alice, refs["a"], share, "10", "2026-11-02")
    valued = {"amount": "50", "currency": "JPY"}
    job = alice.imports(
        refs, *({**leg, **valued} for leg in transferring("a", "b", "4"))
    )

    result = alice.commit(job)

    assert (result["created"], len(result["operation_ids"])) == (2, 1)
    assert alice.balance(refs["b"], share) == 4
    listed = alice.client.get(ASSETS, headers=alice.headers).json()
    assert {asset["fiat_code"] for asset in listed} == {"GEL", None}


async def test_a_statement_with_its_newest_trade_first_keeps_every_lot(
    alice: Owner,
) -> None:
    """The sale is listed before the purchase of the same day it draws on."""
    current = alice.account(allow_negative=True)
    share = alice.created(
        ASSETS,
        {
            "class": "security",
            "name": "Share S",
            "identifiers": [{"scheme": "isin", "value": ISIN}],
        },
    )
    trade = {"asset_hint": ISIN, "account_ref": "current"}
    job = alice.imports(
        {"current": current},
        payment("60", type="sell", direction="in", quantity="4", **trade),
        payment("100", type="buy", quantity="10", **trade),
    )

    result = alice.commit(job)

    bought, sold = map(alice.operation, result["operation_ids"])
    assert (bought["type"], sold["type"]) == ("buy", "sell")
    [lot] = bought["movements"][0]["lots"]
    [drawn] = sold["movements"][0]["lots"]
    assert drawn["lot_id"] == lot["lot_id"]
    assert alice.balance(current, share) == 6


async def test_skipped_items_write_nothing_and_are_counted(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    current = alice.account()
    job = alice.imports({"current": current}, credit(), credit("7", external_id="T-1"))
    alice.decide(job, 2, decision="skip", reason="Not mine")

    result = alice.commit(job)

    assert (result["created"], result["linked"], result["skipped"]) == (1, 0, 1)
    written = await rows(api_uow, alice)
    assert (written["operations"], written["evidence_links"]) == (1, 1)
    assert written["operation_sources"] == 0


async def test_an_external_id_is_kept_by_the_first_operation_that_has_it(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    """A bank gives a payment and its fee one ID, and another ID is recorded."""
    current = alice.account(allow_negative=True)
    earlier = alice.post(
        type="cash_out",
        account_id=current,
        asset_id=alice.asset("GEL"),
        quantity="55",
        booked_on="2026-11-20",
    )
    await record_source(api_uow, alice.owner_id, earlier, current, "T-9")
    job = alice.imports(
        {"current": current},
        payment(external_id="T-1"),
        payment("1", type="fee", external_id="T-1"),
        payment("77", external_id="T-9"),
    )
    alice.decide(job, 3, decision="create")

    result = alice.commit(job)

    async with api_uow.owner_transaction(alice.owner_id) as session:
        found = await session.execute(
            select(operation_sources.c.external_id, operation_sources.c.operation_id)
        )
        assert {row.external_id: str(row.operation_id) for row in found} == {
            "T-1": result["operation_ids"][0],
            "T-9": earlier,
        }


async def test_a_committed_import_shows_its_result_and_takes_no_change(
    alice: Owner,
) -> None:
    job = alice.imports({"current": alice.account()}, credit())
    before = alice.imported(job)

    alice.commit(job)

    after = alice.imported(job)
    assert (before["committed_at"], before["commit_result"]) == (None, None)
    assert after["stage"] == "committed"
    assert datetime.fromisoformat(after["committed_at"]) == datetime(
        2026, 12, 1, 9, 0, tzinfo=UTC
    )
    assert after["commit_result"] == {"created": 1, "linked": 0, "skipped": 0}
    [listed] = alice.client.get(IMPORTS, headers=alice.headers).json()["items"]
    assert listed == after
    changed = alice.client.patch(
        f"{IMPORTS}/{job}/items/{alice.items(job)[0]['id']}",
        json={"decision": "create"},
        headers=alice.headers,
    )
    assert changed.json()["error"]["reason"] == "import_not_in_review"


# The balances of the whole batch.


async def test_a_day_that_ends_covered_commits_in_whatever_order_it_is_listed(
    alice: Owner,
) -> None:
    """Newest first: the debit is listed above the credits that pay for it."""
    current = alice.account()
    job = alice.imports(
        {"current": current},
        payment("120"),
        credit("70"),
        credit("60", booked_on="2026-11-09"),
    )

    alice.commit(job)

    assert alice.balance(current, alice.asset("GEL")) == 10


async def test_an_adopted_opening_takes_the_later_credits_of_its_import(
    alice: Owner,
) -> None:
    """The earlier opening alone leaves the payment of 5 November short: the credit
    that covers it comes later in the same statement."""
    current = alice.account(opened_on=None)
    gel = alice.asset("GEL")
    alice.created(
        SNAPSHOTS,
        {
            "account_id": current,
            "asset_id": gel,
            "observed_on": "2026-11-04",
            "quantity": "100",
            "purpose": "opening",
            "source": "Entered by hand",
        },
    )
    alice.post(
        type="cash_out",
        account_id=current,
        asset_id=gel,
        quantity="90",
        booked_on="2026-11-05",
    )
    job = alice.imports(
        {"current": current},
        balance("0", "opening", booked_on="2026-10-01"),
        credit("100", booked_on="2026-10-15"),
    )
    alice.decide(job, 1, decision="create", adopt_as_opening=True)

    result = alice.commit(job)

    assert alice.balance(current, gel) == 10
    listed = alice.client.get(SNAPSHOTS, headers=alice.headers).json()
    active = {
        found["id"]: (found["observed_on"], found["purpose"])
        for found in listed
        if found["active"]
    }
    assert active[result["snapshot_ids"][0]] == ("2026-09-30", "opening")
    assert sorted(active.values()) == [
        ("2026-09-30", "opening"),
        ("2026-11-04", "statement"),
    ]


async def test_a_batch_that_ends_a_day_short_posts_nothing(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    current = alice.account()
    gel = alice.asset("GEL")
    job = alice.imports(
        {"current": current},
        credit("60"),
        payment("100"),
        credit("50", booked_on="2026-11-11"),
    )
    before = await rows(api_uow, alice)

    status, error = alice.refused(job)

    assert (status, error["reason"]) == (409, "insufficient_quantity")
    assert error["shortfall"] == {
        "holder": {"kind": "account", "account_id": current},
        "asset_id": gel,
        "bucket": "available",
        "on": "2026-11-10",
        "quantity": "40.000000000000000000",
    }
    assert await rows(api_uow, alice) == before
    assert alice.imported(job)["stage"] == "review"


# What is refused, and what a refusal leaves.


async def test_undecided_items_are_named_and_nothing_is_posted(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    job = alice.imports(
        {"current": alice.account()}, credit(), credit(currency=None), payment("9")
    )
    ids = [item["id"] for item in alice.items(job)]
    alice.decide(job, 3, decision="skip", reason="Not mine")
    before = await rows(api_uow, alice)

    status, error = alice.refused(job)

    assert (status, error["reason"]) == (409, "unresolved_items")
    assert error["item_ids"] == [ids[1]]
    assert await rows(api_uow, alice) == before
    # Nothing was matched again: the item was unresolved as the owner saw it.
    assert alice.imported(job)["revision"] == 2


async def test_a_stale_revision_and_another_stage_are_refused(alice: Owner) -> None:
    job = alice.imports({"current": alice.account()}, credit())
    waiting = alice.client.post(
        IMPORTS, files={"file": ("statement.csv", b"a,b")}, headers=alice.headers
    ).json()["import_id"]

    stale = alice.client.post(
        f"{IMPORTS}/{job}/commit", json={"expected_revision": 2}, headers=alice.headers
    )
    not_read_yet = send_commit(alice.client, alice.headers, waiting)

    assert stale.status_code == not_read_yet.status_code == 409
    assert stale.json()["error"]["reason"] == "stale_revision"
    assert stale.json()["error"]["current_revision"] == 1
    assert not_read_yet.json()["error"]["reason"] == "import_not_in_review"


@pytest.mark.parametrize(
    "body", [{}, {"expected_revision": 0}, {"expected_revision": 1, "force": True}]
)
async def test_an_invalid_body_is_refused(alice: Owner, body: Json) -> None:
    response = alice.client.post(
        f"{IMPORTS}/{new_id()}/commit", json=body, headers=alice.headers
    )

    assert response.status_code == 422


async def test_every_item_that_cannot_be_posted_is_named_at_once(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    components = [{"component": "fee", "amount": "2", "currency": "GEL"}]
    job = alice.imports(
        {"current": alice.account()},
        credit(booked_on=None),
        credit("7", components=components),
        credit("8", account_ref="unknown"),
    )
    for seq in (1, 2, 3):
        alice.decide(job, seq, decision="create")
    before = await rows(api_uow, alice)

    assert alice.refused_fields(job) == [
        (1, "booked_on", "missing"),
        (2, "components", "not_applicable"),
        (3, "account_id", "missing"),
    ]
    assert await rows(api_uow, alice) == before


async def test_an_item_commits_once_the_owner_clears_its_components(
    alice: Owner,
) -> None:
    current = alice.account()
    components = [{"component": "fee", "amount": "2", "currency": "GEL"}]
    job = alice.imports({"current": current}, credit(components=components))

    alice.decide(job, 1, decision="create", edits={"components": None})
    alice.commit(job)

    assert alice.balance(current, alice.asset("GEL")) == 100


async def test_income_on_an_asset_the_owner_does_not_have_waits_until_it_is_cleared(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    current = alice.account()
    job = alice.imports(
        {"current": current},
        credit("7"),
        credit("85", type="dividend", asset_hint=ISIN),
    )
    before = await rows(api_uow, alice)

    assert alice.refused_fields(job) == [(2, "asset_hint", "unknown_asset")]
    assert await rows(api_uow, alice) == before

    alice.decide(job, 2, decision="create", edits={"asset_hint": None})
    alice.commit(job)

    assert alice.balance(current, alice.asset("GEL")) == 92


async def test_income_commits_once_the_asset_it_names_is_registered(
    alice: Owner, request: pytest.FixtureRequest
) -> None:
    job = alice.imports(
        {"current": alice.account()},
        credit("85", type="dividend", asset_hint=ISIN),
    )
    assert alice.refused_fields(job) == [(1, "asset_hint", "unknown_asset")]

    share: str = request.getfixturevalue("share")
    [dividend] = alice.commit(job)["operation_ids"]

    [revision] = alice.operation(dividend)["revisions"]
    assert revision["payload"]["related_asset_id"] == share


async def test_a_ledger_refusal_names_the_item_it_met(alice: Owner) -> None:
    closed = alice.account(allow_negative=True)
    response = alice.client.patch(
        f"{ACCOUNTS}/{closed}", json={"closed_on": "2026-11-20"}, headers=alice.headers
    )
    assert response.status_code == 200, response.text
    accounts = {"current": closed}

    late = alice.imports(accounts, credit(), credit("7", booked_on="2026-11-21"))
    not_a_deposit = alice.imports(accounts, credit("9"), terms())

    assert alice.refused_fields(late) == [(2, "booked_on", "account_closed")]
    assert alice.refused_fields(not_a_deposit) == [(2, "terms", "not_a_term_deposit")]


# Records that change between the review and the commit.


async def test_a_refused_commit_keeps_the_new_matches_and_no_key(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    current = alice.account(allow_negative=True)
    accounts = {"current": current}
    job = alice.imports(accounts, payment(), credit("7"))
    assert [item["proposal"] for item in alice.items(job)] == [
        {
            "decision": "create",
            "target_id": None,
            "received_on": None,
            "expected_revision": None,
            "with_item_id": None,
        }
    ] * 2
    by_hand = alice.post(
        type="cash_out",
        account_id=current,
        asset_id=alice.asset("GEL"),
        quantity="100",
        booked_on="2026-11-10",
    )
    before = await rows(api_uow, alice)

    status, error = alice.refused(job)

    first, second = alice.items(job)
    assert (status, error["reason"]) == (409, "unresolved_items")
    assert error["item_ids"] == [first["id"]]
    assert first["proposal"] is None
    assert [each["target_id"] for each in first["candidates"]] == [by_hand]
    assert second["proposal"]["decision"] == "create"
    assert alice.imported(job)["revision"] == 2
    assert await rows(api_uow, alice) == before
    # The owner now links the row, and the same key commits.
    alice.decide(job, 1, decision="link", target_id=by_hand)
    done = send_commit(alice.client, alice.headers, job, key="commit")
    assert done.status_code == 200, done.text
    assert (done.json()["created"], done.json()["linked"]) == (1, 1)
    assert alice.operation(by_hand)["evidence"][0]["import_id"] == job


async def test_the_owners_own_decision_stands_beside_a_new_record(
    alice: Owner,
) -> None:
    current = alice.account(allow_negative=True)
    job = alice.imports({"current": current}, payment())
    alice.decide(job, 1, decision="create")
    alice.post(
        type="cash_out",
        account_id=current,
        asset_id=alice.asset("GEL"),
        quantity="100",
        booked_on="2026-11-10",
    )

    alice.commit(job)

    assert alice.balance(current, alice.asset("GEL")) == -200


def pending(alice: Owner, current: str, savings: str) -> Json:
    return {
        "type": "transfer",
        "from_account_id": current,
        "to_account_id": savings,
        "asset_id": alice.asset("GEL"),
        "quantity": "100",
        "sent_on": "2026-11-08",
    }


async def test_a_receipt_is_checked_against_the_revision_it_was_matched_with(
    alice: Owner,
) -> None:
    current, savings = alice.account(allow_negative=True), alice.account()
    transfer = pending(alice, current, savings)
    sent = alice.post(**transfer)
    receipt = credit(type="transfer", account_ref="savings")
    job = alice.imports({"savings": savings}, receipt)
    alice.decide(job, 1, decision="link", target_id=sent)
    corrected = alice.client.post(
        f"{OPERATIONS}/{sent}/corrections",
        json={
            "expected_revision": 1,
            "reason": "Sent a day earlier",
            "replace": {**transfer, "sent_on": "2026-11-07"},
        },
        headers=alice.headers,
    )
    assert corrected.status_code == 201, corrected.text

    status, error = alice.refused(job)

    assert (status, error["reason"]) == (409, "stale_revision")
    assert error["current_revision"] == alice.imported(job)["revision"] == 3
    assert alice.items(job)[0]["proposal"]["expected_revision"] == 2
    result = alice.commit(job)
    assert (result["created"], result["linked"]) == (0, 1)
    found = alice.operation(sent)
    assert (found["revision"], found["movements"][-1]["effective_on"]) == (
        3,
        "2026-11-10",
    )
    assert found["revisions"][-1]["payload"]["sent_on"] == "2026-11-07"


async def test_a_link_to_a_record_no_longer_in_force_is_refused(alice: Owner) -> None:
    current = alice.account(allow_negative=True)
    gel = alice.asset("GEL")
    paid = alice.post(
        type="cash_out",
        account_id=current,
        asset_id=gel,
        quantity="100",
        booked_on="2026-11-10",
    )
    observed: Json = {
        "account_id": current,
        "asset_id": gel,
        "observed_on": "2026-11-30",
        "quantity": "5",
        "purpose": "statement",
        "source": "Entered by hand",
    }
    snapshot = alice.created(SNAPSHOTS, observed)
    job = alice.imports(
        {"current": current}, payment(), balance("5", booked_on="2026-11-30")
    )
    alice.decide(job, 1, decision="link", target_id=paid)
    alice.decide(job, 2, decision="link", target_id=snapshot)

    alice.created(
        SNAPSHOTS,
        {**observed, "quantity": "6", "supersedes_id": snapshot, "reason": "Mistyped"},
    )
    voided = alice.client.post(
        f"{OPERATIONS}/{paid}/corrections",
        json={"expected_revision": 1, "reason": "Never happened", "void": True},
        headers=alice.headers,
    )
    assert voided.status_code == 201, voided.text

    assert alice.refused_fields(job) == [
        (1, "target_id", "not_active"),
        (2, "target_id", "not_active"),
    ]


async def test_a_linked_balance_shows_the_evidence_of_both_imports(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    accounts = {"current": alice.account(opened_on=None)}
    row = balance("5", booked_on="2026-11-30")
    first = alice.imports(accounts, row, content=b"one file")
    [snapshot] = alice.commit(first)["snapshot_ids"]

    second = alice.imports(accounts, row, content=b"one file")
    result = alice.commit(second)

    assert (result["linked"], result["snapshot_ids"]) == (1, [])
    [listed] = alice.client.get(SNAPSHOTS, headers=alice.headers).json()
    assert listed["id"] == snapshot
    assert [each["import_id"] for each in listed["evidence"]] == [first, second]
    async with api_uow.owner_transaction(alice.owner_id) as session:
        refs = await session.scalar(select(func.count()).select_from(evidence_refs))
        links = await session.scalar(select(func.count()).select_from(evidence_links))
    assert refs == links == 2


# The lots of a batch, whichever way the statement lists its rows.

IN_BOTH_ORDERS = pytest.mark.parametrize(
    "newest_first", [False, True], ids=["oldest-first", "newest-first"]
)


@pytest.fixture
def share(alice: Owner) -> str:
    return alice.created(
        ASSETS,
        {
            "class": "security",
            "name": "Share S",
            "identifiers": [{"scheme": "isin", "value": ISIN}],
        },
    )


def moving(type_: str, direction: str, account: str, **fields: object) -> Json:
    """One leg of an exchange or a transfer, on 10 November unless ``fields`` say
    otherwise. It moves units if they name a ``quantity``, and else 100 GEL."""
    if "quantity" in fields:
        fields = {"amount": None, "currency": None, "asset_hint": ISIN, **fields}
    given: Json = {"type": type_, "direction": direction, **fields}
    return payment(account_ref=account, **given)


def transferring(sender: str, receiver: str, quantity: str) -> list[Json]:
    return [
        moving(
            "transfer",
            direction,
            account,
            counter_account_ref=counter,
            quantity=quantity,
            external_id=f"{sender}-{receiver}",
        )
        for direction, account, counter in (
            ("out", sender, receiver),
            ("in", receiver, sender),
        )
    ]


def bought(alice: Owner, account: str, share: str, units: str, on: str) -> str:
    """The lot of a purchase by hand."""
    operation = alice.post(
        type="buy",
        custody_account_id=account,
        asset_id=share,
        units=units,
        cash_account_id=account,
        trade_amount="10",
        trade_currency="GEL",
        trade_on=on,
    )
    lot: str = alice.operation(operation)["movements"][0]["lots"][0]["lot_id"]
    return lot


def lots_of(alice: Owner, account: str, share: str) -> dict[str | None, Decimal]:
    """The units of each lot at the account, and under ``None`` those of no lot."""
    found = alice.client.get(
        "/api/v1/lots",
        params={"account_id": account, "asset_id": share, "as_of": "2026-11-30"},
        headers=alice.headers,
    )
    assert found.status_code == 200, found.text
    held: dict[str | None, Decimal] = {}
    for each in found.json()["items"]:
        lot = each["lot"] and each["lot"]["id"]
        held[lot] = held.get(lot, Decimal(0)) + Decimal(each["quantity"])
    return held


@IN_BOTH_ORDERS
@pytest.mark.parametrize("older_lot", [False, True], ids=["none-held", "older-held"])
async def test_a_chain_of_transfers_carries_its_lots_whichever_is_listed_first(
    alice: Owner, share: str, newest_first: bool, older_lot: bool
) -> None:
    """The second sends on what the first brought that day."""
    refs = {name: alice.account(allow_negative=True) for name in ("a", "b", "c")}
    carried = bought(alice, refs["a"], share, "10", "2026-11-02")
    older = bought(alice, refs["b"], share, "5", "2026-11-03") if older_lot else None
    rows = [*transferring("a", "b", "4"), *transferring("b", "c", "3")]

    alice.commit(alice.imports(refs, *(reversed(rows) if newest_first else rows)))

    assert lots_of(alice, refs["a"], share) == {carried: 6}
    if older is not None:
        # Either lot may have gone on, and nobody guesses which.
        assert lots_of(alice, refs["b"], share) == {carried: 4, older: 5, None: -3}
        assert lots_of(alice, refs["c"], share) == {None: 3}
    else:
        assert lots_of(alice, refs["b"], share) == {carried: 1}
        assert lots_of(alice, refs["c"], share) == {carried: 3}


@IN_BOTH_ORDERS
async def test_a_transfer_follows_the_exchange_that_brought_its_units(
    alice: Owner, share: str, newest_first: bool
) -> None:
    refs = {name: alice.account(allow_negative=True) for name in ("a", "b")}
    older = bought(alice, refs["a"], share, "5", "2026-11-02")
    rows = [
        moving("fx", "out", "a", external_id="FX-1"),
        moving("fx", "in", "a", quantity="4", external_id="FX-1"),
        *transferring("a", "b", "2"),
    ]

    alice.commit(alice.imports(refs, *(reversed(rows) if newest_first else rows)))

    assert lots_of(alice, refs["a"], share) == {older: 5, None: 2}
    assert lots_of(alice, refs["b"], share) == {None: 2}


@IN_BOTH_ORDERS
async def test_an_exchange_is_posted_after_what_its_units_may_come_from(
    alice: Owner, share: str, newest_first: bool
) -> None:
    """Its cash came on the 10th, but its units left on the 12th, after a purchase
    on the 11th."""
    refs = {"a": alice.account(allow_negative=True)}
    older = bought(alice, refs["a"], share, "5", "2026-11-02")
    rows = [
        moving("fx", "in", "a", external_id="FX-1"),
        payment(
            type="buy",
            account_ref="a",
            asset_hint=ISIN,
            quantity="10",
            booked_on="2026-11-11",
        ),
        moving(
            "fx", "out", "a", quantity="3", external_id="FX-1", booked_on="2026-11-12"
        ),
    ]

    result = alice.commit(
        alice.imports(refs, *(reversed(rows) if newest_first else rows))
    )

    bought_first, exchanged = map(alice.operation, result["operation_ids"])
    assert (bought_first["type"], exchanged["type"]) == ("buy", "fx")
    [lot] = bought_first["movements"][0]["lots"]
    assert lots_of(alice, refs["a"], share) == {
        older: 5,
        lot["lot_id"]: 10,
        None: -3,
    }


async def test_a_lot_conflict_inside_the_batch_names_its_items(
    api_uow: UnitOfWork, alice: Owner, share: str
) -> None:
    """There and back on one day: whichever goes first, the other brings units its
    lot can't be told from. The operations were rolled back, so naming them would
    say nothing."""
    refs = {name: alice.account(allow_negative=True) for name in ("a", "b")}
    for account in refs.values():
        bought(alice, account, share, "10", "2026-11-02")
    job = alice.imports(
        refs, *transferring("a", "b", "4"), *transferring("b", "a", "3")
    )
    before = await rows(api_uow, alice)

    status, error = alice.refused(job)

    assert (status, error["reason"]) == (409, "lot_allocation_conflict")
    assert error["operation_ids"] == []
    assert error["item_ids"] == [item["id"] for item in alice.items(job)[:2]]
    assert await rows(api_uow, alice) == before


# An adopted opening under draws already recorded.


def with_an_opening(
    alice: Owner, share: str, units: str, on: str = "2026-11-04"
) -> str:
    """An account whose history by hand starts at the end of 4 November, unless
    ``on`` says otherwise."""
    account = alice.account(allow_negative=True, opened_on=None)
    alice.created(
        SNAPSHOTS,
        {
            "account_id": account,
            "asset_id": share,
            "observed_on": on,
            "quantity": units,
            "purpose": "opening",
            "source": "Entered by hand",
        },
    )
    return account


def sold(
    alice: Owner, account: str, share: str, units: str, on: str, **lots: Any
) -> str:
    return alice.post(
        type="sell",
        custody_account_id=account,
        asset_id=share,
        units=units,
        cash_account_id=account,
        proceeds="10",
        currency="GEL",
        trade_on=on,
        **lots,
    )


def earlier_opening(units: str) -> Json:
    return {
        **balance("0", "opening", booked_on="2026-10-01"),
        "amount": None,
        "currency": None,
        "asset_hint": ISIN,
        "quantity": units,
    }


def earlier_purchase(units: str, on: str) -> Json:
    return payment(type="buy", asset_hint=ISIN, quantity=units, booked_on=on)


@pytest.mark.parametrize("purchases", [["10"], ["1", "9"]], ids=["one-buy", "two-buys"])
async def test_an_adopted_opening_takes_the_purchases_of_its_import_for_its_lots_too(
    alice: Owner, share: str, purchases: list[str]
) -> None:
    """Until every purchase is in, the holding is too small for the draws recorded
    after it: by hand the purchases would go in first."""
    account = with_an_opening(alice, share, "10")
    lot = bought(alice, account, share, "2", "2026-11-05")
    sold(alice, account, share, "3", "2026-11-06")
    sold(
        alice,
        account,
        share,
        "2",
        "2026-11-07",
        lots=[{"lot_id": lot, "quantity": "2"}],
    )
    job = alice.imports(
        {"current": account},
        earlier_opening("0"),
        *(
            earlier_purchase(units, f"2026-10-{15 + number}")
            for number, units in enumerate(purchases)
        ),
    )
    alice.decide(job, 1, decision="create", adopt_as_opening=True)

    alice.commit(job)

    assert alice.balance(account, share) == 7
    held = lots_of(alice, account, share)
    assert held[None] == -3
    assert sum(held.values()) == 7
    assert lot not in held


async def test_a_draw_of_the_batch_counts_the_units_its_adopted_opening_holds(
    alice: Owner, share: str
) -> None:
    """The sale could be of the opening's units, which are of no lot, though the
    purchase is the only lot there is."""
    account = with_an_opening(alice, share, "6")
    job = alice.imports(
        {"current": account},
        payment(
            type="sell",
            direction="in",
            asset_hint=ISIN,
            quantity="2",
            booked_on="2026-10-20",
        ),
        earlier_purchase("5", "2026-10-15"),
        earlier_opening("3"),
    )
    alice.decide(job, 3, decision="create", adopt_as_opening=True)

    result = alice.commit(job)

    purchase = alice.operation(result["operation_ids"][0])
    lot = purchase["movements"][0]["lots"][0]["lot_id"]
    held = lots_of(alice, account, share)
    assert held[lot] == 5
    assert held[None] == 1


async def test_an_adopted_opening_that_breaks_a_recorded_draw_is_refused(
    api_uow: UnitOfWork, alice: Owner, share: str
) -> None:
    """The sale was taken from the only lot there was. The opening now holds units
    of no lot, which could be the ones that were sold."""
    account = with_an_opening(alice, share, "0")
    bought(alice, account, share, "5", "2026-11-05")
    sale = sold(alice, account, share, "2", "2026-11-06")
    job = alice.imports(
        {"current": account}, earlier_opening("3"), earlier_purchase("1", "2026-10-15")
    )
    alice.decide(job, 1, decision="create", adopt_as_opening=True)
    before = await rows(api_uow, alice)

    status, error = alice.refused(job)

    assert (status, error["reason"]) == (409, "lot_allocation_conflict")
    assert error["operation_ids"] == [sale]
    assert "item_ids" not in error
    assert await rows(api_uow, alice) == before


# A closing balance adopted over the rows before it.


def trade(type_: str, units: str, on: str) -> Json:
    direction = "in" if type_ == "sell" else "out"
    return payment(
        type=type_, direction=direction, asset_hint=ISIN, quantity=units, booked_on=on
    )


def closing(units: str) -> Json:
    """At the end of 31 October."""
    return {
        **earlier_opening(units),
        "balance_role": "closing",
        "booked_on": "2026-10-31",
    }


def adopting(alice: Owner, job: str) -> Json:
    """The commit, once the owner adopts the one balance of the import."""
    [seq] = [
        item["seq"]
        for item in alice.items(job)
        if item["fields"]["kind"] == "balance_snapshot"
    ]
    alice.decide(job, seq, decision="create", adopt_as_opening=True)
    return alice.commit(job)


def lots_opened(alice: Owner, result: Json) -> list[str]:
    """Those of the commit's purchases, in the order of their days."""
    posted = sorted(
        map(alice.operation, result["operation_ids"]),
        key=lambda operation: operation["occurred_on"],
    )
    return [
        operation["movements"][0]["lots"][0]["lot_id"]
        for operation in posted
        if operation["type"] == "buy"
    ]


@IN_BOTH_ORDERS
async def test_a_closing_balance_the_rows_do_not_explain_can_be_adopted(
    alice: Owner, share: str, newest_first: bool
) -> None:
    """Its other units may have been there before the sale, so the sale's lot is
    unknown. By hand, the opening would go in first."""
    account = alice.account(allow_negative=True, opened_on=None)
    listed = [
        trade("buy", "5", "2026-10-01"),
        trade("sell", "2", "2026-10-05"),
        closing("10"),
    ]
    if newest_first:
        listed.reverse()

    result = adopting(alice, alice.imports({"current": account}, *listed))

    [lot] = lots_opened(alice, result)
    assert alice.balance(account, share) == 10
    assert lots_of(alice, account, share) == {lot: 5, None: 5}


async def test_an_adopted_closing_counts_the_purchase_already_recorded(
    alice: Owner, share: str
) -> None:
    account = alice.account(allow_negative=True, opened_on=None)
    lot = bought(alice, account, share, "5", "2026-10-01")

    adopting(
        alice,
        alice.imports(
            {"current": account}, trade("sell", "2", "2026-10-05"), closing("10")
        ),
    )

    assert alice.balance(account, share) == 10
    assert lots_of(alice, account, share) == {lot: 5, None: 5}


@IN_BOTH_ORDERS
async def test_a_closing_balance_the_rows_explain_keeps_their_lots(
    alice: Owner, share: str, newest_first: bool
) -> None:
    account = alice.account(allow_negative=True, opened_on=None)
    listed = [
        trade("buy", "5", "2026-10-01"),
        trade("sell", "2", "2026-10-05"),
        trade("buy", "4", "2026-10-20"),
        closing("7"),
    ]
    if newest_first:
        listed.reverse()

    result = adopting(alice, alice.imports({"current": account}, *listed))

    first, second = lots_opened(alice, result)
    assert lots_of(alice, account, share) == {first: 3, second: 4}


async def test_rows_of_the_closing_day_keep_their_lots_too(
    alice: Owner, share: str
) -> None:
    """The balance is of the day's end, after both sales."""
    account = alice.account(allow_negative=True, opened_on=None)
    job = alice.imports(
        {"current": account},
        closing("2"),
        trade("sell", "1", "2026-10-31"),
        trade("sell", "2", "2026-10-31"),
        trade("buy", "5", "2026-10-01"),
    )

    result = adopting(alice, job)

    [lot] = lots_opened(alice, result)
    assert lots_of(alice, account, share) == {lot: 2}


async def test_rows_that_reach_the_closing_balance_only_halfway_do_not_explain_it(
    alice: Owner, share: str
) -> None:
    """9 less 2 is the 7 it states, but 3 more were sold before it."""
    account = alice.account(allow_negative=True, opened_on=None)
    job = alice.imports(
        {"current": account},
        trade("buy", "9", "2026-10-01"),
        trade("sell", "2", "2026-10-05"),
        trade("sell", "3", "2026-10-06"),
        closing("7"),
    )

    result = adopting(alice, job)

    [lot] = lots_opened(alice, result)
    assert alice.balance(account, share) == 7
    assert lots_of(alice, account, share) == {lot: 9, None: -2}


# An opening recorded before the import, over the rows of its earlier days.


@pytest.mark.parametrize(
    "days", [("2026-10-05", "2026-10-06"), ("2026-10-31", "2026-10-31")]
)
async def test_rows_that_reach_a_recorded_opening_only_halfway_do_not_explain_it(
    alice: Owner, share: str, days: tuple[str, str]
) -> None:
    """20 less 10 is the 10 it states, but 10 more were sold before it."""
    account = with_an_opening(alice, share, "10", on="2026-10-31")
    job = alice.imports(
        {"current": account},
        trade("buy", "20", "2026-10-01"),
        *(trade("sell", "10", day) for day in days),
    )

    result = alice.commit(job)

    [lot] = lots_opened(alice, result)
    assert alice.balance(account, share) == 10
    assert lots_of(alice, account, share) == {lot: 20, None: -10}


@IN_BOTH_ORDERS
async def test_a_recorded_opening_the_rows_explain_keeps_their_lots(
    alice: Owner, share: str, newest_first: bool
) -> None:
    """After the sale alone the rows are 4 short of it."""
    account = with_an_opening(alice, share, "7", on="2026-10-31")
    listed = [
        trade("buy", "5", "2026-10-01"),
        trade("sell", "2", "2026-10-05"),
        trade("buy", "4", "2026-10-20"),
    ]
    if newest_first:
        listed.reverse()

    result = alice.commit(alice.imports({"current": account}, *listed))

    first, second = lots_opened(alice, result)
    assert lots_of(alice, account, share) == {first: 3, second: 4}


async def test_rows_of_a_recorded_openings_day_keep_their_lots_too(
    alice: Owner, share: str
) -> None:
    """It is of the day's end, after both sales, and is there before either."""
    account = with_an_opening(alice, share, "2", on="2026-10-31")
    job = alice.imports(
        {"current": account},
        trade("sell", "1", "2026-11-05"),
        trade("sell", "1", "2026-10-31"),
        trade("sell", "2", "2026-10-31"),
        trade("buy", "5", "2026-10-01"),
    )

    result = alice.commit(job)

    [lot] = lots_opened(alice, result)
    assert lots_of(alice, account, share) == {lot: 1}


async def test_a_closing_balance_adopted_under_a_recorded_opening_keeps_the_lots(
    alice: Owner, share: str
) -> None:
    account = with_an_opening(alice, share, "7")
    job = alice.imports(
        {"current": account},
        trade("buy", "5", "2026-10-01"),
        trade("sell", "2", "2026-10-05"),
        trade("buy", "4", "2026-10-20"),
        closing("7"),
    )

    result = adopting(alice, job)

    first, second = lots_opened(alice, result)
    assert lots_of(alice, account, share) == {first: 3, second: 4}


@pytest.mark.parametrize(
    ("recorded", "adopted", "of_the_lot", "of_none"),
    [("10", "3", Decimal(3), None), ("3", "10", Decimal(5), Decimal(5))],
    ids=["the-rows-explain-the-adopted", "the-rows-explain-the-recorded"],
)
async def test_an_adopted_opening_is_judged_in_place_of_the_recorded_one(
    alice: Owner,
    share: str,
    recorded: str,
    adopted: str,
    of_the_lot: Decimal,
    of_none: Decimal | None,
) -> None:
    """It takes the recorded one's place, so only what it holds counts."""
    account = with_an_opening(alice, share, recorded)
    job = alice.imports(
        {"current": account},
        trade("buy", "5", "2026-10-01"),
        trade("sell", "2", "2026-10-05"),
        closing(adopted),
    )

    result = adopting(alice, job)

    [lot] = lots_opened(alice, result)
    held = lots_of(alice, account, share)
    assert (held[lot], held.get(None)) == (of_the_lot, of_none)


async def test_a_transfer_the_batch_completes_explains_a_recorded_opening_once(
    alice: Owner, share: str
) -> None:
    """By hand, the transfer took no lot: the sale that explains the opening wasn't
    in yet. The import brings it, and states the transfer again."""
    sender = with_an_opening(alice, share, "5", on="2026-10-31")
    refs = {"a": sender, "b": alice.account(allow_negative=True, opened_on=None)}
    lot = bought(alice, sender, share, "10", "2026-10-01")
    alice.post(
        type="transfer",
        from_account_id=sender,
        to_account_id=refs["b"],
        asset_id=share,
        quantity="4",
        sent_on="2026-10-05",
    )
    received = moving("transfer", "in", "b", quantity="4", booked_on="2026-10-07")

    result = alice.commit(
        alice.imports(
            refs, received, {**trade("sell", "1", "2026-10-10"), "account_ref": "a"}
        )
    )

    assert (result["created"], result["linked"]) == (1, 1)
    assert lots_of(alice, sender, share) == {lot: 5}
    assert lots_of(alice, refs["b"], share) == {lot: 4}


async def test_under_a_recorded_opening_nothing_explains_a_draw_keeps_the_lots_it_names(
    alice: Owner, share: str
) -> None:
    """The recorded transfer names its lot, and its receipt doesn't change that. The
    sale names none."""
    sender = with_an_opening(alice, share, "10", on="2026-10-31")
    refs = {"a": sender, "b": alice.account(allow_negative=True, opened_on=None)}
    lot = bought(alice, sender, share, "8", "2026-10-01")
    alice.post(
        type="transfer",
        from_account_id=sender,
        to_account_id=refs["b"],
        asset_id=share,
        quantity="4",
        sent_on="2026-10-05",
        lots=[{"lot_id": lot, "quantity": "4"}],
    )
    received = moving("transfer", "in", "b", quantity="4", booked_on="2026-10-07")

    alice.commit(
        alice.imports(
            refs, received, {**trade("sell", "1", "2026-10-10"), "account_ref": "a"}
        )
    )

    assert lots_of(alice, sender, share) == {lot: 4, None: 6}
    assert lots_of(alice, refs["b"], share) == {lot: 4}


async def test_a_transfer_the_batch_completes_explains_a_closing_balance_once(
    alice: Owner, share: str
) -> None:
    """Its sending is recorded, and the correction that receives it states it again."""
    refs = {
        name: alice.account(allow_negative=True, opened_on=None) for name in ("a", "b")
    }
    lot = bought(alice, refs["a"], share, "10", "2026-10-01")
    alice.post(
        type="transfer",
        from_account_id=refs["a"],
        to_account_id=refs["b"],
        asset_id=share,
        quantity="4",
        sent_on="2026-10-05",
    )
    received = moving("transfer", "in", "b", quantity="4", booked_on="2026-10-07")

    result = adopting(
        alice,
        alice.imports(
            refs,
            received,
            {**trade("sell", "1", "2026-10-10"), "account_ref": "a"},
            {**closing("5"), "account_ref": "a"},
        ),
    )

    assert (result["created"], result["linked"]) == (2, 1)
    assert lots_of(alice, refs["a"], share) == {lot: 5}
    assert lots_of(alice, refs["b"], share) == {lot: 4}


# Contract terms of one day.


async def test_two_terms_of_one_account_and_day_are_refused_until_one_is_skipped(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    """A version is its account's and day's, so one would replace the other."""
    refs = {"current": alice.account("term_deposit")}
    job = alice.imports(
        refs, terms(), terms(rate="5"), terms(rate="6", effective_on="2026-11-03")
    )
    before = await rows(api_uow, alice)

    assert alice.refused_fields(job) == [
        (1, "terms.effective_on", "duplicate_terms"),
        (2, "terms.effective_on", "duplicate_terms"),
    ]
    assert await rows(api_uow, alice) == before

    alice.decide(job, 1, decision="skip", reason="The older rate")
    result = alice.commit(job)

    assert (result["created"], len(set(result["terms_ids"]))) == (2, 2)
    async with api_uow.owner_transaction(alice.owner_id) as session:
        rates = await session.scalars(
            select(deposit_terms.c.rate).order_by(deposit_terms.c.effective_on)
        )
        assert list(rates) == [5, 6]


async def test_terms_replace_the_recorded_version_of_their_day_whole(
    alice: Owner,
) -> None:
    deposit = alice.account("term_deposit")
    recorded = {**terms()["terms"], "rate": "4", "top_ups": True}
    response = alice.client.patch(
        f"{ACCOUNTS}/{deposit}", json={"terms": recorded}, headers=alice.headers
    )
    assert response.status_code == 200, response.text

    alice.commit(alice.imports({"current": deposit}, terms(top_ups="any time")))

    account = alice.client.get(f"{ACCOUNTS}/{deposit}", headers=alice.headers).json()
    assert (account["terms"]["top_ups"], account["terms"]["notes"]) == (
        None,
        "any time",
    )


# Only the end of a batch counts, for its lots as for its balances.


@IN_BOTH_ORDERS
async def test_an_older_statement_commits_after_a_newer_one(
    alice: Owner, share: str, newest_first: bool
) -> None:
    """After October's purchase alone, November's sale could be of either lot. After
    October's sale it is of its own again."""
    account = alice.account(allow_negative=True, opened_on=None)
    november = alice.commit(
        alice.imports(
            {"current": account},
            trade("buy", "5", "2026-11-05"),
            trade("sell", "3", "2026-11-06"),
        )
    )
    [lot] = lots_opened(alice, november)
    october = [trade("buy", "10", "2026-10-15"), trade("sell", "10", "2026-10-20")]
    if newest_first:
        october.reverse()

    alice.commit(alice.imports({"current": account}, *october))

    assert lots_of(alice, account, share) == {lot: 2}


async def test_an_older_statement_that_leaves_a_recorded_sale_two_lots_is_refused(
    api_uow: UnitOfWork, alice: Owner, share: str
) -> None:
    account = alice.account(allow_negative=True, opened_on=None)
    bought(alice, account, share, "5", "2026-11-05")
    sale = sold(alice, account, share, "3", "2026-11-06")
    job = alice.imports({"current": account}, trade("buy", "10", "2026-10-15"))
    before = await rows(api_uow, alice)

    status, error = alice.refused(job)

    assert (status, error["reason"]) == (409, "lot_allocation_conflict")
    assert error["operation_ids"] == [sale]
    assert await rows(api_uow, alice) == before


async def test_a_batch_short_of_units_is_told_so_before_any_lot_conflict(
    alice: Owner, share: str
) -> None:
    account = alice.account(allow_negative=True)
    bought(alice, account, share, "10", "2026-11-02")
    sold(alice, account, share, "8", "2026-11-10")
    job = alice.imports({"current": account}, trade("sell", "5", "2026-11-05"))

    status, error = alice.refused(job)

    assert (status, error["reason"]) == (409, "insufficient_quantity")
    shortfall = error["shortfall"]
    assert shortfall["on"] == "2026-11-10"
    assert Decimal(shortfall["quantity"]) == 3


# The decisions, committed with the records.


def decisions(alice: Owner, job: str) -> list[Json | None]:
    return [item["decision"] for item in alice.items(job)]


def pending_items(alice: Owner, job: str) -> list[Json]:
    found = alice.client.get(
        f"{IMPORTS}/{job}/items", params={"status": "pending"}, headers=alice.headers
    )
    listed: list[Json] = found.json()["items"]
    return listed


async def test_a_commit_records_the_proposals_it_accepted_as_decisions(
    alice: Owner,
) -> None:
    refs = {
        "current": alice.account(allow_negative=True),
        "savings": alice.account(),
    }
    listed = [
        credit("7", external_id="T-1"),
        payment(type="transfer", counter_account_ref="savings"),
        credit(type="transfer", account_ref="savings", counter_account_ref="current"),
        credit("9"),
    ]
    first = alice.imports(refs, *listed, content=b"one file")
    alice.decide(first, 4, decision="skip", reason="Not mine")
    assert len(pending_items(alice, first)) == 3

    records = alice.commit(first)["operation_ids"]
    again = alice.imports(refs, *listed[:3], content=b"one file")
    alice.commit(again)

    def decided(decision: str, partner: str | None, **fields: Any) -> Json:
        return {
            "decision": decision,
            "target_id": None,
            "with_item_id": partner,
            "reason": None,
            "adopt_as_opening": False,
            # That of the import as it was committed.
            "decided_revision": 2,
            **fields,
        }

    ids = [item["id"] for item in alice.items(first)]
    assert pending_items(alice, first) == pending_items(alice, again) == []
    assert decisions(alice, first) == [
        decided("create", None),
        decided("create", ids[2]),
        decided("create", ids[1]),
        decided("skip", None, reason="Not mine"),
    ]
    paid, transfer = records
    ids = [item["id"] for item in alice.items(again)]
    assert decisions(alice, again) == [
        decided("link", None, target_id=paid, decided_revision=1),
        decided("link", ids[2], target_id=transfer, decided_revision=1),
        decided("link", ids[1], target_id=transfer, decided_revision=1),
    ]


async def test_a_refused_commit_leaves_its_clear_items_undecided(alice: Owner) -> None:
    """Whether the refusal comes before a posting, or after them all."""
    account = alice.account()
    unresolved = alice.imports({"current": account}, credit(), credit(currency=None))
    short = alice.imports({"current": account}, credit("5"), payment("9"))

    for job, reason in (
        (unresolved, "unresolved_items"),
        (short, "insufficient_quantity"),
    ):
        _, error = alice.refused(job)

        assert error["reason"] == reason
        assert decisions(alice, job) == [None, None]
        assert len(pending_items(alice, job)) == 2


# A refusal that brings the matches up to date.


async def test_a_receiving_statement_uploaded_first_finds_the_transfer_at_its_commit(
    alice: Owner,
) -> None:
    """Both were matched before either was committed, when nothing was in transit."""
    refs = {"current": alice.account(allow_negative=True), "savings": alice.account()}
    sending = alice.imports(
        refs, payment(type="transfer", counter_account_ref="savings")
    )
    receiving = alice.imports(
        refs, credit(type="transfer", account_ref="savings", booked_on="2026-11-12")
    )
    [transfer] = alice.commit(sending)["operation_ids"]
    [receipt] = alice.items(receiving)
    assert (receipt["proposal"], receipt["candidates"]) == (None, [])

    status, error = alice.refused(receiving)

    assert (status, error["reason"]) == (409, "unresolved_items")
    assert error["item_ids"] == [receipt["id"]]
    [matched] = alice.items(receiving)
    assert matched["proposal"] == {
        "decision": "link",
        "target_id": transfer,
        "received_on": "2026-11-12",
        "expected_revision": 1,
        "with_item_id": None,
    }
    assert matched["decision"] is None
    assert alice.imported(receiving)["revision"] == 2
    result = alice.commit(receiving)
    assert (result["created"], result["linked"]) == (0, 1)
    assert alice.operation(transfer)["movements"][-1]["effective_on"] == "2026-11-12"


async def test_an_unresolved_item_hides_no_outdated_proposal_beside_it(
    api_uow: UnitOfWork, alice: Owner
) -> None:
    current = alice.account(allow_negative=True)
    job = alice.imports(
        {"current": current}, credit(currency=None), payment(), credit("7")
    )
    by_hand = alice.post(
        type="cash_out",
        account_id=current,
        asset_id=alice.asset("GEL"),
        quantity="100",
        booked_on="2026-11-10",
    )
    before = await rows(api_uow, alice)

    refusals = [alice.refused(job) for _ in range(2)]

    unresolved, outdated, clear = alice.items(job)
    for status, error in refusals:
        assert (status, error["reason"]) == (409, "unresolved_items")
        assert error["item_ids"] == [unresolved["id"], outdated["id"]]
    assert outdated["proposal"] is None
    assert [each["target_id"] for each in outdated["candidates"]] == [by_hand]
    assert clear["proposal"]["decision"] == "create"
    # The second found nothing more to change.
    assert alice.imported(job)["revision"] == 2
    assert await rows(api_uow, alice) == before


# An imported opening that an earlier one displaces.


@pytest.mark.parametrize("by_hand", [False, True], ids=["by-import", "by-hand"])
async def test_a_displaced_opening_keeps_its_evidence_as_a_checkpoint(
    api_uow: UnitOfWork, alice: Owner, by_hand: bool
) -> None:
    refs = {"current": alice.account(opened_on=None)}
    november = [balance("100", "opening", booked_on="2026-11-01"), credit("5")]
    first = alice.imports(refs, *november, content=b"november")
    opening = adopting(alice, first)["snapshot_ids"][0]

    if by_hand:
        alice.post(
            type="cash_in",
            account_id=refs["current"],
            currency="GEL",
            quantity="100",
            booked_on="2026-10-15",
        )
        alice.created(
            SNAPSHOTS,
            {
                "account_id": refs["current"],
                "asset_id": alice.asset("GEL"),
                "observed_on": "2026-09-30",
                "quantity": "0",
                "purpose": "opening",
                "source": "Entered by hand",
                "adopt_as_opening": True,
            },
        )
    else:
        october = [
            balance("0", "opening", booked_on="2026-10-01"),
            credit("100", booked_on="2026-10-15"),
        ]
        adopting(alice, alice.imports(refs, *october))

    def on_31_october() -> tuple[Json, Json]:
        """The displaced opening, and the checkpoint that repeats it."""
        listed = alice.client.get(
            SNAPSHOTS, params={"date": "2026-10-31"}, headers=alice.headers
        ).json()
        [old] = [each for each in listed if not each["active"]]
        [copy] = [each for each in listed if each["active"]]
        return old, copy

    displaced, checkpoint = on_31_october()
    assert displaced["id"] == checkpoint["supersedes_id"] == opening
    assert (checkpoint["purpose"], checkpoint["reason"]) == (
        "statement",
        "demoted_by_backfill",
    )
    [evidence] = checkpoint["evidence"]
    assert (evidence["import_id"], evidence["locator"]) == (first, "rows:1")
    assert displaced["evidence"] == checkpoint["evidence"]
    async with api_uow.owner_transaction(alice.owner_id) as session:
        source = await session.execute(
            select(
                balance_snapshots.c.source_kind, balance_snapshots.c.import_job_id
            ).where(balance_snapshots.c.id == UUID(checkpoint["id"]))
        )
        assert tuple(source.one()) == ("import", UUID(first))

    again = alice.imports(refs, *november, content=b"november")

    [stated, _] = alice.items(again)
    assert stated["proposal"]["target_id"] == checkpoint["id"]
    assert stated["candidates"][0]["rule"] == "reupload"
    assert alice.commit(again)["linked"] == 2
    assert [each["import_id"] for each in on_31_october()[1]["evidence"]] == [
        first,
        again,
    ]

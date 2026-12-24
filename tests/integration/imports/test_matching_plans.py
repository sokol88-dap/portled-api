"""Matching right after a bulk commit, before PostgreSQL has statistics of what the
commit wrote (docs/import-pipeline.md#matching-after-a-bulk-commit).

A plan is judged by the rows it reads for each item, never by its time. The tables are
in a database of the test's own, where nothing analyzes them behind its back.
"""

import json
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Generator, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, text
from sqlalchemy.ext.asyncio import AsyncEngine

from src.api.app import create_app
from src.common.clock import FixedClock
from src.common.ids import OwnerId
from src.config import ApiSettings
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork
from src.imports import drafts, repository, results
from src.imports.core.matching import Outcome
from support.controlled_extractor import ControlledExtractor
from support.drafts import committed, import_items

if TYPE_CHECKING:
    from conftest import CheckReasons, IdentityProvider, WorkerDatabase

# What a commit writes and matching reads.
TABLES = (
    "operations",
    "operation_revisions",
    "movements",
    "operation_sources",
    "balance_snapshots",
    "deposit_terms",
    "evidence_links",
    "evidence_refs",
    "draft_items",
    "document_fragments",
)
# Of each kind of item. A plan that reads every row of the owner's for each item
# reads at least OF_EACH rows an item. The four kinds fit in one chunk.
OF_EACH = 120
# One lookup of an item reads its record, its legs and their operation: a few rows.
ROWS_PER_ITEM = 30

type Json = dict[str, Any]


def created(response: httpx2.Response) -> str:
    assert response.status_code == 201, response.text
    record_id: str = response.json()["id"]
    return record_id


@dataclass(frozen=True, slots=True)
class Bank:
    """An owner with a current, a savings and a deposit account, in a database of its
    own."""

    client: TestClient
    extractor: ControlledExtractor
    headers: dict[str, str]
    owner: OwnerId
    accounts: dict[str, str]
    engine: AsyncEngine

    def imports(self, items: Sequence[Json], content: bytes) -> str:
        return import_items(
            self.client, self.extractor, self.headers, self.accounts, items, content
        )

    def commit(self, items: Sequence[Json], content: bytes) -> None:
        committed(self.client, self.headers, self.imports(items, content))


@pytest.fixture
async def migrator(unmigrated_database: WorkerDatabase) -> AsyncIterator[AsyncEngine]:
    """The owner of the tables, which no background process analyzes."""
    unmigrated_database.migrate()
    engine = create_database_engine(
        unmigrated_database.settings_for("portled_migrator")
    )
    async with engine.begin() as connection:
        for table in TABLES:
            await connection.execute(
                text(f"ALTER TABLE portled.{table} SET (autovacuum_enabled = off)")
            )
    yield engine
    await engine.dispose()


@pytest.fixture
def bank(
    unmigrated_database: WorkerDatabase,
    migrator: AsyncEngine,
    api_settings: ApiSettings,
    clock: FixedClock,
    identity_provider: IdentityProvider,
    check_reasons: CheckReasons,
) -> Iterator[Bank]:
    database = unmigrated_database.settings_for("portled_api")
    settings = api_settings.model_copy(update={"database": database})
    headers = identity_provider.bearer("alice")
    with (
        check_reasons(create_app(settings, clock)) as app,
        TestClient(app, base_url=settings.public_url) as client,
    ):
        institution = created(
            client.post(
                "/api/v1/institutions",
                json={"name": "Bank A", "type": "bank", "country": "GE"},
                headers=headers,
            )
        )
        account = {
            "tracking_mode": "ledger",
            "institution_id": institution,
            "currencies": ["GEL"],
            "allow_negative": True,
        }
        accounts = {
            ref: created(
                client.post(
                    "/api/v1/accounts",
                    json={**account, "kind": kind, "label": ref},
                    headers=headers,
                )
            )
            for ref, kind in (
                ("current", "bank"),
                ("savings", "bank"),
                ("deposit", "term_deposit"),
            )
        }
        me = client.get("/api/v1/auth/me", headers=headers).json()
        yield Bank(
            client,
            ControlledExtractor(client, identity_provider.service_token()),
            headers,
            OwnerId(UUID(me["id"])),
            accounts,
            create_database_engine(database),
        )


def row(amount: int, **fields: object) -> Json:
    return {
        "kind": "operation",
        "account_ref": "current",
        "booked_on": "2026-11-10",
        "amount": str(amount),
        "currency": "GEL",
        **fields,
    }


def statement(numbers: range) -> list[Json]:
    """For each number, a payment with an ID, a sending to the savings account and a
    balance, each of an amount of its own, and terms of a day of their own."""
    rows: list[Json] = []
    for number in numbers:
        rows += [
            row(number, type="cash_out", direction="out", external_id=f"T-{number}"),
            row(
                10_000 + number,
                type="transfer",
                direction="out",
                counter_account_ref="savings",
            ),
            row(20_000 + number, kind="balance_snapshot"),
            {
                "kind": "contract_terms",
                "account_ref": "deposit",
                "terms": {
                    "effective_on": f"{date(2000, 1, 1) + timedelta(days=number)}",
                    "rate": "4",
                    "rate_unit": "percent_per_year",
                },
            },
        ]
    return rows


def receipts(numbers: range) -> list[Json]:
    """The other statement: what the savings account received of the sendings."""
    return [
        row(
            10_000 + number,
            type="transfer",
            direction="in",
            account_ref="savings",
            booked_on="2026-11-12",
        )
        for number in numbers
    ]


@contextmanager
def statements_sent() -> Generator[list[tuple[str, Any]]]:
    sent: list[tuple[str, Any]] = []

    def note(*args: Any) -> None:
        sent.append((args[2], args[3]))

    event.listen(Engine, "before_cursor_execute", note)
    try:
        yield sent
    finally:
        event.remove(Engine, "before_cursor_execute", note)


async def matched(
    bank: Bank, import_id: str
) -> tuple[list[Outcome], list[tuple[str, Any]]]:
    """What matching finds for the import, and the statements it sends."""
    async with UnitOfWork(bank.engine).owner_transaction(bank.owner) as session:
        job = await repository.find_import(session, UUID(import_id))
        assert job is not None
        assert job.attempt_id is not None
        draft = await drafts.read_draft(session, job.attempt_id)
        refs = await drafts.account_refs(session, job.attempt_id)
        reading = await results.reading_of(
            session, job.attempt_id, drafts.mapped_accounts(refs), draft.edits
        )
        facts = await results.facts_of(session, reading, draft.item_ids)
        with statements_sent() as sent:
            found = await results.matched(
                session, job.file.id, list(facts.values()), {}
            )
        return found, sent


def nodes(plan: Json) -> Iterator[Json]:
    yield plan
    for inner in plan.get("Plans", []):
        yield from nodes(inner)


def rows_read(plan: Json) -> float:
    """Every row a node returned or threw away, over all its loops."""
    thrown_away = (
        "Rows Removed by Filter",
        "Rows Removed by Join Filter",
        "Rows Removed by Index Recheck",
    )
    read: float = sum(
        (node["Actual Rows"] + sum(node.get(name, 0) for name in thrown_away))
        * node["Actual Loops"]
        for node in nodes(plan)
    )
    return read


@dataclass(slots=True)
class Reads:
    """How many rows a statement read at most, and returned, over its runs."""

    read: float = 0
    returned: float = 0


async def explained(
    bank: Bank, sent: Sequence[tuple[str, Any]]
) -> defaultdict[str, Reads]:
    """Run each statement again as it was sent, and add up what it read."""
    found: defaultdict[str, Reads] = defaultdict(Reads)
    async with UnitOfWork(bank.engine).owner_transaction(bank.owner) as session:
        connection = await session.connection()
        for statement_sent, parameters in sent:
            rows = await connection.exec_driver_sql(
                f"EXPLAIN (ANALYZE, FORMAT JSON) {statement_sent}", parameters
            )
            # asyncpg returns json as text, and psycopg as the value.
            sent_back: object = rows.scalar_one()
            text_of = sent_back if isinstance(sent_back, str) else json.dumps(sent_back)
            plans: list[Json] = json.loads(text_of)
            plan = plans[0]["Plan"]
            reads = found[statement_sent]
            reads.read = max(reads.read, rows_read(plan))
            reads.returned += plan["Actual Rows"]
    return found


def supersede_a_balance(bank: Bank, like: int) -> None:
    """One balance of the amount that row ``like`` states, corrected since."""
    [gel] = bank.client.get(
        "/api/v1/assets", params={"identifier": "GEL"}, headers=bank.headers
    ).json()
    mistaken = {
        "account_id": bank.accounts["current"],
        "asset_id": gel["id"],
        "observed_on": "2026-11-10",
        "quantity": str(20_000 + like),
        "purpose": "statement",
        "source": "Entered by hand",
    }
    snapshots = "/api/v1/balance-snapshots"
    first = created(bank.client.post(snapshots, json=mistaken, headers=bank.headers))
    corrected = {
        **mistaken,
        "quantity": "1",
        "supersedes_id": first,
        "reason": "Mistyped",
    }
    created(bank.client.post(snapshots, json=corrected, headers=bank.headers))


@pytest.mark.parametrize("statistics", ["stale", "none"])
async def test_no_matching_query_reads_the_ledger_once_for_each_item(
    bank: Bank, migrator: AsyncEngine, statistics: str
) -> None:
    """Statistics from when the owner had one record of each kind, or no statistics
    at all, as in a new installation's first import."""
    if statistics == "stale":
        bank.commit(statement(range(9_000, 9_001)), b"one row of each")
        async with migrator.begin() as connection:
            for table in TABLES:
                await connection.execute(text(f"ANALYZE portled.{table}"))
    numbers = range(1, OF_EACH + 1)
    items = statement(numbers)
    bank.commit(items, b"a year")
    supersede_a_balance(bank, like=1)

    again = await matched(bank, bank.imports(items, b"a year"))
    received = await matched(bank, bank.imports(receipts(numbers), b"savings"))

    returned: Counter[str] = Counter()
    for (outcomes, sent), size in ((again, len(items)), (received, OF_EACH)):
        proposed = Counter(
            each.proposal and each.proposal.decision for each in outcomes
        )
        assert proposed == {"link": size}
        found = await explained(bank, sent)
        too_many = {
            sql: reads.read
            for sql, reads in found.items()
            if reads.read > ROWS_PER_ITEM * size
        }
        assert too_many == {}
        returned.update({sql: int(reads.returned) for sql, reads in found.items()})
    # A query that found nothing would pass whatever its plan.
    assert [sql for sql, rows in returned.items() if rows == 0] == []
    await bank.engine.dispose()

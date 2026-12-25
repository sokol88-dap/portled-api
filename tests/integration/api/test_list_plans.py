"""A page of a list, in either order, reads a few rows for each record it shows, not
every record of its owner (docs/testing.md#query-plans).

A plan is judged by the rows it reads, never by its time. The tables are in a database
of the test's own, where nothing analyzes them behind its back.
"""

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from src.common.ids import OwnerId, new_id
from src.common.ordering import SortOrder
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork
from src.imports import service as imports
from src.imports.schemas import ImportFilters
from src.ledger import service as ledger
from src.ledger.schemas import OperationFilters
from support.query_plans import (
    Plan,
    Sent,
    plan_of,
    rows_read,
    rows_scanned,
    statements_sent,
)

if TYPE_CHECKING:
    from conftest import WorkerDatabase

# Of each owner. Four operations share a day, and four imports a time.
RECORDS = 2_000
VOIDED = 200
LEGS = 2 * RECORDS
LIMIT = 50
# One operation of a page reads its row, its legs, and their components and lots, and
# one import its row and its parts: a few rows.
ROWS_PER_RECORD = 30
MOST_FOR_A_PAGE = ROWS_PER_RECORD * (LIMIT + 1)
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
ORDERS: tuple[SortOrder, ...] = ("asc", "desc")

TABLES = (
    "operations",
    "operation_revisions",
    "movements",
    "operation_components",
    "lots",
    "lot_allocations",
    "stored_files",
    "import_jobs",
    "job_leases",
    "import_attempts",
    "import_chunks",
)

OWNER = "CAST(:owner AS uuid)"


def id_of(kind: str, number: str = "n") -> str:
    """SQL for the ID of an owner's record: it needs no lookup to be referenced."""
    return f"md5(concat_ws('/', '{kind}', CAST({OWNER} AS text), {number}))::uuid"


NUMBERS = "generate_series(CAST(:first AS int), CAST(:last AS int)) AS n"
# Every operation is a transfer between one of two accounts and the savings account.
# One in ten is voided: its legs are those of its first revision, and not current.
# The first leg nets a fee, and both legs carry units of the owner's one lot, which
# the first operation opened.
IS_VOIDED = "(n / 2) % 10 = 0"
OPERATIONS = (
    f"""
    INSERT INTO portled.operations
           (owner_id, id, type, current_revision, status, occurred_on)
    SELECT {OWNER}, {id_of("operation")}, 'transfer',
           CASE WHEN {IS_VOIDED} THEN 2 ELSE 1 END,
           CASE WHEN {IS_VOIDED} THEN 'voided' ELSE 'active' END,
           DATE '2020-01-01' + n / 4
      FROM {NUMBERS}
    """,
    f"""
    INSERT INTO portled.operation_revisions
           (owner_id, id, operation_id, revision, kind, type, payload)
    SELECT {OWNER}, {id_of("original")}, {id_of("operation")}, 1, 'original',
           'transfer', '{{}}'
      FROM {NUMBERS}
    """,
    f"""
    INSERT INTO portled.operation_revisions
           (owner_id, id, operation_id, revision, kind, type, payload, reason)
    SELECT {OWNER}, {id_of("void")}, {id_of("operation")}, 2, 'void',
           'transfer', '{{}}', 'Entered twice'
      FROM {NUMBERS} WHERE {IS_VOIDED}
    """,
    f"""
    INSERT INTO portled.movements
           (owner_id, id, operation_id, revision_id, leg_no, holder_kind, account_id,
            asset_id, bucket, quantity, effective_on, role, is_current)
    SELECT {OWNER}, {id_of("leg", "n, leg_no")}, {id_of("operation")},
           {id_of("original")}, leg_no, 'account',
           CASE leg_no WHEN 1 THEN {id_of("account", "n % 2")}
                       ELSE {id_of("account", "2")} END,
           {id_of("asset", "0")}, 'available', CASE leg_no WHEN 1 THEN -1 ELSE 1 END,
           DATE '2020-01-01' + n / 4,
           CASE leg_no WHEN 1 THEN 'transfer_out' ELSE 'transfer_in' END,
           NOT ({IS_VOIDED})
      FROM {NUMBERS}, generate_series(1, 2) AS leg_no
    """,
    f"""
    INSERT INTO portled.operation_components
           (owner_id, id, revision_id, component, amount, asset_id, booked_movement_id)
    SELECT {OWNER}, {id_of("fee")}, {id_of("original")}, 'fee', 0.1,
           {id_of("asset", "0")}, {id_of("leg", "n, 1")}
      FROM {NUMBERS}
    """,
    f"""
    INSERT INTO portled.lots
           (owner_id, id, asset_id, origin_operation_id, acquired_on,
            original_quantity, cost_status)
    SELECT {OWNER}, {id_of("lot", "1")}, {id_of("asset", "0")}, {id_of("operation")},
           DATE '2020-01-01', {RECORDS}, 'unknown'
      FROM {NUMBERS} WHERE n = 1
    """,
    f"""
    INSERT INTO portled.lot_allocations
           (owner_id, id, movement_id, lot_id, asset_id, quantity, basis)
    SELECT {OWNER}, {id_of("allocation", "n, leg_no")}, {id_of("leg", "n, leg_no")},
           {id_of("lot", "1")}, {id_of("asset", "0")},
           CASE leg_no WHEN 1 THEN -1 ELSE 1 END, 'explicit'
      FROM {NUMBERS}, generate_series(1, 2) AS leg_no
    """,
)
# Every import is in review: it has had a lease, and its attempt a chunk.
IMPORTS = (
    f"""
    INSERT INTO portled.stored_files
           (owner_id, id, sha256, size_bytes, storage_key, storage_state,
            original_filename, declared_content_type)
    SELECT {OWNER}, {id_of("file")}, sha256(CAST({id_of("file")} AS text)::bytea), 3,
           'owners/' || CAST({OWNER} AS text) || '/originals/' || {id_of("file")},
           'stored', 'a.csv', 'text/csv'
      FROM {NUMBERS}
    """,
    f"""
    INSERT INTO portled.import_jobs
           (owner_id, id, job_type, file_id, stage, queued_at, next_claim_at)
    SELECT {OWNER}, {id_of("job")}, 'document_extraction', {id_of("file")}, 'review',
           TIMESTAMPTZ '2026-01-01 00:00Z' + n / 4 * INTERVAL '1 minute', now()
      FROM {NUMBERS}
    """,
    f"""
    INSERT INTO portled.import_attempts
           (owner_id, id, job_id, attempt_no, file_id, status, started_at,
            inference_location)
    SELECT {OWNER}, {id_of("attempt")}, {id_of("job")}, 1, {id_of("file")},
           'completed', now(), 'local'
      FROM {NUMBERS}
    """,
    f"""
    INSERT INTO portled.job_leases
           (owner_id, id, job_id, attempt_id, token_sha256, holder, claimed_at,
            expires_at, duration_seconds, progressed, ended_at, end_reason)
    SELECT {OWNER}, {id_of("lease")}, {id_of("job")}, {id_of("attempt")},
           sha256(CAST({id_of("lease")} AS text)::bytea), 'controlled-1',
           now() - INTERVAL '90 seconds', now(), 90, TRUE, now(), 'completed'
      FROM {NUMBERS}
    """,
    f"""
    INSERT INTO portled.import_chunks
           (owner_id, id, attempt_id, chunk_no, digest, locator, result, lease_id,
            saved_at)
    SELECT {OWNER}, {id_of("chunk")}, {id_of("attempt")}, 1,
           sha256('a chunk'::bytea), 'rows:1', '{{}}', {id_of("lease")}, now()
      FROM {NUMBERS}
    """,
    f"""
    UPDATE portled.import_jobs
       SET current_attempt_id = {id_of("attempt")}, current_lease_id = {id_of("lease")}
      FROM {NUMBERS} WHERE id = {id_of("job")}
    """,
)


@dataclass(frozen=True, slots=True)
class Database:
    """One of the test's own, as its tables' owner writes it and as the API reads it."""

    migrator: AsyncEngine
    api: UnitOfWork

    async def add(self, owner: OwnerId, first: int, last: int) -> None:
        """The owner's records of these numbers, in both lists."""
        numbered = {"owner": owner, "first": first, "last": last}
        async with UnitOfWork(self.migrator).owner_transaction(owner) as session:
            for statement in (*OPERATIONS, *IMPORTS):
                await session.execute(text(statement), numbered)

    async def analyze(self) -> None:
        async with self.migrator.begin() as connection:
            for table in TABLES:
                await connection.execute(text(f"ANALYZE portled.{table}"))

    async def new_owner(self) -> OwnerId:
        """An owner with three accounts and an asset, and no record yet."""
        owner = OwnerId(new_id())
        async with UnitOfWork(self.migrator).owner_transaction(owner) as session:
            for statement in (
                (
                    "INSERT INTO portled.users (id, identity_issuer, identity_subject)"
                    f" VALUES ({OWNER}, 'https://identity.example', CAST({OWNER} AS text))"
                ),
                (
                    "INSERT INTO portled.accounts"
                    " (owner_id, id, kind, label, tracking_mode)"
                    f" SELECT {OWNER}, {id_of('account')}, 'wallet', 'Wallet', 'ledger'"
                    " FROM generate_series(0, 2) AS n"
                ),
                (
                    "INSERT INTO portled.assets (owner_id, id, asset_class, name)"
                    f" SELECT {OWNER}, {id_of('asset', '0')}, 'crypto', 'Coin C'"
                ),
            ):
                await session.execute(text(statement), {"owner": owner})
        return owner


@pytest.fixture
async def database(unmigrated_database: WorkerDatabase) -> AsyncIterator[Database]:
    unmigrated_database.migrate()
    migrator = create_database_engine(
        unmigrated_database.settings_for("portled_migrator")
    )
    api = create_database_engine(unmigrated_database.settings_for("portled_api"))
    async with migrator.begin() as connection:
        for table in TABLES:
            await connection.execute(
                text(f"ALTER TABLE portled.{table} SET (autovacuum_enabled = off)")
            )
    yield Database(migrator, UnitOfWork(api))
    await api.dispose()
    await migrator.dispose()


@pytest.fixture
async def alice(database: Database, statistics: str) -> OwnerId:
    """An owner with RECORDS of each kind, beside another with as many. PostgreSQL has
    ``fresh`` statistics of them all, ``stale`` ones of the first of each, or
    ``none``."""
    owners = [await database.new_owner(), await database.new_owner()]
    analyzed_at = {"fresh": RECORDS, "stale": 1, "none": 0}[statistics]
    for owner in owners:
        await database.add(owner, 1, analyzed_at)
    if analyzed_at:
        await database.analyze()
    for owner in owners:
        await database.add(owner, analyzed_at + 1, RECORDS)
    return owners[0]


async def middle(
    database: Database, owner: OwnerId, table: str, sorted_on: str
) -> tuple[Any, UUID]:
    """The sort key half the owner's records come after."""
    async with database.api.owner_transaction(owner) as session:
        row = await session.execute(
            text(
                f"SELECT {sorted_on}, id FROM portled.{table}"
                f" ORDER BY {sorted_on}, id OFFSET {RECORDS // 2} LIMIT 1"
            )
        )
        value, id_ = row.one()
        return value, id_


async def account_of(database: Database, owner: OwnerId) -> UUID:
    """The account half the owner's operations are at, voided ones among them."""
    async with database.api.owner_transaction(owner) as session:
        found: UUID | None = await session.scalar(
            text(f"SELECT {id_of('account', '0')}"), {"owner": owner}
        )
    assert found is not None
    return found


async def operations_page(
    database: Database,
    owner: OwnerId,
    filters: OperationFilters,
    after: tuple[date, UUID] | None,
) -> list[Plan]:
    """The plans of the statements that one page of operations sends."""
    with statements_sent() as sent:
        found = await ledger.list_operations(database.api, owner, filters, after)
    assert len(found) == LIMIT + 1
    # Each active one has what the list reads beside it: a query with nothing to find
    # passes whatever its plan.
    active = [each.movements for each in found if each.status == "active"]
    assert active
    for sent_leg, received_leg in active:
        assert sent_leg.components
        assert sent_leg.lots
        assert received_leg.lots
    return await plans(database, owner, sent)


async def plans(database: Database, owner: OwnerId, sent: Sequence[Sent]) -> list[Plan]:
    async with database.api.owner_transaction(owner) as session:
        return [await plan_of(session, statement) for statement in sent]


def total_read(found: Sequence[Plan]) -> float:
    return sum(rows_read(plan) for plan in found)


@pytest.mark.parametrize("statistics", ["fresh"])
async def test_a_page_of_operations_reads_a_few_rows_for_each_it_shows(
    database: Database, alice: OwnerId
) -> None:
    half_way = await middle(database, alice, "operations", "occurred_on")

    read = {
        (order, "first" if after is None else "middle"): total_read(
            await operations_page(
                database, alice, OperationFilters(order=order, limit=LIMIT), after
            )
        )
        for order in ORDERS
        for after in (None, half_way)
    }

    assert {page: rows for page, rows in read.items() if rows > MOST_FOR_A_PAGE} == {}


@pytest.mark.parametrize("statistics", ["fresh"])
async def test_a_page_of_imports_reads_a_few_rows_for_each_it_shows(
    database: Database, alice: OwnerId
) -> None:
    half_way = await middle(database, alice, "import_jobs", "queued_at")

    read: dict[tuple[str, str], float] = {}
    for order in ORDERS:
        for after in (None, half_way):
            filters = ImportFilters(order=order, limit=LIMIT)
            with statements_sent() as sent:
                found = await imports.list_imports(
                    database.api, alice, filters, after, NOW
                )
            assert len(found) == LIMIT + 1
            # Each has the parts the list reads beside it.
            assert all(each.extracted and each.chunks_saved for each in found)
            page = (order, "first" if after is None else "middle")
            read[page] = total_read(await plans(database, alice, sent))

    assert {page: rows for page, rows in read.items() if rows > MOST_FOR_A_PAGE} == {}


@pytest.mark.parametrize("statistics", ["fresh", "stale", "none"])
@pytest.mark.parametrize("include_voided", [False, True])
async def test_a_page_of_an_accounts_operations_reads_each_of_the_owners_once_at_most(
    database: Database, alice: OwnerId, include_voided: bool
) -> None:
    account = await account_of(database, alice)
    half_way = await middle(database, alice, "operations", "occurred_on")
    # Each voided operation has the revision it voids, and the void.
    most = {
        "operations": RECORDS,
        "movements": LEGS,
        "operation_revisions": 2 * VOIDED if include_voided else 0,
    }

    too_many: dict[tuple[str, str, str], float] = {}
    for order in ORDERS:
        for after in (None, half_way):
            filters = OperationFilters(
                order=order,
                limit=LIMIT,
                account_id=account,
                include_voided=include_voided,
            )
            for plan in await operations_page(database, alice, filters, after):
                for table, rows in most.items():
                    scanned = rows_scanned(plan, table)
                    if scanned > rows:
                        page = "first" if after is None else "middle"
                        too_many[order, page, table] = scanned

    assert too_many == {}

"""A14 (spec §8): isolation in PostgreSQL under the runtime roles, extraction jobs
included."""

from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

import pytest
from sqlalchemy import Table, insert, select, update
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.auth.identity import ServiceCaller
from src.auth.tables import users
from src.catalog.tables import owner_settings
from src.common.clock import FixedClock
from src.common.ids import new_id
from src.db.errors import violated_constraint
from src.db.uow import UnitOfWork
from src.imports import jobs
from src.imports.core.results import ChunkResult, CompleteRequest
from src.imports.core.retries import RetryPolicy
from src.imports.internal_schemas import ClaimRequest
from src.imports.jobs import JobQueue, LeaseTerms
from src.imports.object_store import OriginalStore
from src.imports.tables import (
    draft_items,
    evidence_refs,
    import_attempts,
    import_jobs,
    job_leases,
)
from src.ledger.tables import (
    balance_snapshots,
    idempotency_keys,
    lot_allocations,
    lots,
    movements,
    operation_components,
    operation_links,
    operation_revisions,
    operation_sources,
    operations,
)
from src.portfolio.tables import quotes
from support.controlled_extractor import recorded, statement

if TYPE_CHECKING:
    from conftest import Ledger, MakeLedger, MakeUser, UploadDirectly

RLS_VIOLATION = "violates row-level security policy"


async def visible_owners(session: AsyncSession) -> tuple[list[UUID], list[UUID]]:
    return (
        list(await session.scalars(select(users.c.id))),
        list(await session.scalars(select(owner_settings.c.owner_id))),
    )


async def test_a_select_without_where_returns_only_the_owners_rows(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    alice, boris = await make_user("alice"), await make_user("boris")

    async with api_uow.owner_transaction(alice) as session:
        seen_by_alice = await visible_owners(session)
    async with api_uow.owner_transaction(boris) as session:
        seen_by_boris = await visible_owners(session)

    assert seen_by_alice == ([alice], [alice])
    assert seen_by_boris == ([boris], [boris])


async def test_alice_cannot_insert_a_row_for_boris(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    alice = await make_user("alice")

    with pytest.raises(ProgrammingError, match=RLS_VIOLATION):
        async with api_uow.owner_transaction(alice) as session:
            await session.execute(insert(users).values(id=new_id()))


async def test_alice_cannot_move_her_row_to_boris(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    alice, boris = await make_user("alice"), await make_user("boris")

    with pytest.raises(ProgrammingError, match=RLS_VIOLATION):
        async with api_uow.owner_transaction(alice) as session:
            await session.execute(
                update(owner_settings)
                .where(owner_settings.c.owner_id == alice)
                .values(owner_id=boris)
            )


async def test_an_owner_cannot_change_another_owners_row(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    alice, boris = await make_user("alice"), await make_user("boris")

    async with api_uow.owner_transaction(alice) as session:
        changed = (
            await session.scalars(
                update(users)
                .where(users.c.id == boris)
                .values(status="disabled")
                .returning(users.c.id)
            )
        ).all()

    assert changed == []


async def test_with_no_owner_a_select_returns_no_rows(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    await make_user("alice")

    async with api_uow.system_transaction() as session:
        seen = await visible_owners(session)

    assert seen == ([], [])


async def test_with_no_owner_a_write_fails(api_uow: UnitOfWork) -> None:
    with pytest.raises(ProgrammingError, match=RLS_VIOLATION):
        async with api_uow.system_transaction() as session:
            await session.execute(insert(users).values(id=new_id()))


async def test_a_pooled_connection_serves_alice_boris_and_no_owner_without_leaking(
    single_connection_engine: AsyncEngine, make_user: MakeUser
) -> None:
    uow = UnitOfWork(single_connection_engine)
    alice, boris = await make_user("alice"), await make_user("boris")
    seen: list[tuple[list[UUID], list[UUID]]] = []

    for transaction in (
        uow.owner_transaction(alice),
        uow.owner_transaction(boris),
        uow.system_transaction(),
    ):
        async with transaction as session:
            seen.append(await visible_owners(session))

    assert seen == [([alice], [alice]), ([boris], [boris]), ([], [])]


CLAIM_TERMS = LeaseTerms(
    lease=timedelta(seconds=120), presign_limit=timedelta(seconds=300)
)
RETRIES = RetryPolicy(max_technical_failures=5, base_seconds=30, max_seconds=3600)
EXTRACTOR = ServiceCaller(client_id="portled-doc-extractor")
CLAIM_REQUEST = ClaimRequest.model_validate(
    {
        "job_types": ["document_extraction"],
        "extractor": {
            "instance_id": "a14",
            "extractor_version": "1.0.0",
            "reader_version": "1",
            "chunking_version": "1",
            "schema_version": "1",
            "instruction_version": "1",
            "model_identifier": "controlled",
            "inference_location": "local",
        },
    }
)


async def visible_jobs(session: AsyncSession) -> tuple[list[UUID], ...]:
    return (
        list(await session.scalars(select(import_jobs.c.id))),
        list(await session.scalars(select(job_leases.c.job_id))),
        list(await session.scalars(select(import_attempts.c.job_id))),
    )


@pytest.mark.usefixtures("empty_queue")
async def test_claims_of_alices_and_boriss_jobs_share_a_pooled_connection_safely(
    single_connection_engine: AsyncEngine,
    make_user: MakeUser,
    upload_directly: UploadDirectly,
    original_store: OriginalStore,
    clock: FixedClock,
) -> None:
    """Each claim runs the definer function without an owner, then works in the
    owner of the job it got, on the one connection the pool has."""
    uow = UnitOfWork(single_connection_engine)
    alice, boris = await make_user("alice"), await make_user("boris")
    alices_job = await upload_directly(alice, b"date,amount\n2026-11-30,20.00\n")
    boriss_job = await upload_directly(boris, b"date,amount\n2026-11-30,35.00\n")

    claimed = [
        await jobs.claim(
            JobQueue(uow, original_store, clock, CLAIM_TERMS, RETRIES),
            EXTRACTOR,
            CLAIM_REQUEST,
        )
        for _ in range(2)
    ]

    assert [found and found.job_id for found in claimed] == [alices_job, boriss_job]
    seen: list[tuple[list[UUID], ...]] = []
    for transaction in (
        uow.owner_transaction(alice),
        uow.owner_transaction(boris),
        uow.system_transaction(),
    ):
        async with transaction as session:
            seen.append(await visible_jobs(session))
    assert seen == [
        ([alices_job], [alices_job], [alices_job]),
        ([boriss_job], [boriss_job], [boriss_job]),
        ([], [], []),
    ]


# A statement that is recorded as one chunk.
ONE_CHUNK = "a08_statement"


async def extract_next(queue: JobQueue) -> UUID:
    """Claim the next job, save its chunk and complete it, as an extractor's requests
    do. Returns the job, which is in review."""
    claimed = await jobs.claim(queue, EXTRACTOR, CLAIM_REQUEST)
    assert claimed is not None
    token = claimed.lease.token
    attempt = {"attempt_id": str(claimed.attempt.attempt_id)}
    chunk = {**recorded(ONE_CHUNK, "chunk-1"), **attempt}
    completion = {**recorded(ONE_CHUNK, "complete"), **attempt}
    await jobs.save_chunk(
        queue, token, claimed.job_id, 1, ChunkResult.model_validate(chunk), chunk
    )
    completed = await jobs.complete(
        queue,
        token,
        claimed.job_id,
        CompleteRequest.model_validate(completion),
        completion,
    )
    assert completed.body["stage"] == "review"
    return claimed.job_id


async def visible_results(session: AsyncSession) -> tuple[set[UUID], ...]:
    """The jobs whose items, and whose evidence, the transaction sees."""
    return (
        set(await session.scalars(select(draft_items.c.job_id))),
        set(await session.scalars(select(evidence_refs.c.job_id))),
    )


@pytest.mark.usefixtures("empty_queue")
async def test_jobs_of_alice_and_boris_completed_in_turn_on_a_pooled_connection_stay_apart(
    single_connection_engine: AsyncEngine,
    make_user: MakeUser,
    upload_directly: UploadDirectly,
    original_store: OriginalStore,
    clock: FixedClock,
) -> None:
    """Each completion writes its results in the owner of its own job, right after
    the other owner's job used the same connection."""
    uow = UnitOfWork(single_connection_engine)
    alice, boris = await make_user("alice"), await make_user("boris")
    alices_job = await upload_directly(alice, statement(ONE_CHUNK))
    boriss_job = await upload_directly(boris, statement(ONE_CHUNK))
    queue = JobQueue(uow, original_store, clock, CLAIM_TERMS, RETRIES)

    completed = [await extract_next(queue) for _ in range(2)]

    assert completed == [alices_job, boriss_job]
    seen: list[tuple[set[UUID], ...]] = []
    for transaction in (
        uow.owner_transaction(alice),
        uow.owner_transaction(boris),
        uow.system_transaction(),
    ):
        async with transaction as session:
            seen.append(await visible_results(session))
    assert seen == [({alices_job},) * 2, ({boriss_job},) * 2, (set(),) * 2]


@pytest.fixture
async def ledgers(make_ledger: MakeLedger) -> tuple[Ledger, Ledger]:
    return await make_ledger("alice"), await make_ledger("boris")


LEDGER_TABLES = [
    operations,
    operation_revisions,
    movements,
    operation_components,
    operation_links,
    operation_sources,
    lots,
    lot_allocations,
    balance_snapshots,
    quotes,
    idempotency_keys,
]


@pytest.mark.parametrize(
    "table", [pytest.param(table, id=table.name) for table in LEDGER_TABLES]
)
async def test_each_ledger_table_shows_only_the_owners_rows(
    api_uow: UnitOfWork, ledgers: tuple[Ledger, Ledger], table: Table
) -> None:
    alice, boris = ledgers
    seen: list[set[UUID]] = []

    for transaction in (
        api_uow.owner_transaction(alice.owner),
        api_uow.owner_transaction(boris.owner),
        api_uow.system_transaction(),
    ):
        async with transaction as session:
            seen.append(set(await session.scalars(select(table.c.owner_id))))

    assert seen == [{alice.owner}, {boris.owner}, set()]


@pytest.mark.parametrize("foreign_leg", ["sending", "receiving"])
async def test_a_transfer_leg_on_another_owners_account_is_rejected_by_the_composite_foreign_key(
    api_uow: UnitOfWork, ledgers: tuple[Ledger, Ledger], foreign_leg: str
) -> None:
    alice, boris = ledgers
    sender = boris.sender if foreign_leg == "sending" else alice.sender
    receiver = boris.receiver if foreign_leg == "receiving" else alice.receiver

    with pytest.raises(IntegrityError) as refused:
        async with api_uow.owner_transaction(alice.owner) as session:
            await session.execute(
                insert(movements),
                alice.transfer_legs(sender, receiver, (new_id(), new_id())),
            )

    assert (
        violated_constraint(refused.value)
        == "fk_movements_owner_id_account_id_accounts"
    )


async def test_a_movement_written_for_another_owner_is_rejected_by_with_check(
    api_uow: UnitOfWork, ledgers: tuple[Ledger, Ledger]
) -> None:
    """Every reference is one of Boris's rows, so only the row policy can refuse it."""
    alice, boris = ledgers

    with pytest.raises(ProgrammingError, match=RLS_VIOLATION):
        async with api_uow.owner_transaction(alice.owner) as session:
            await session.execute(
                insert(movements),
                boris.transfer_legs(boris.sender, boris.receiver, (new_id(), new_id())),
            )


async def test_a_lot_allocation_cannot_reach_another_owners_lot_or_movement(
    api_uow: UnitOfWork, ledgers: tuple[Ledger, Ledger]
) -> None:
    """Boris may write this allocation, so only Alice's ownership can refuse it.

    Every asset has one owner, so an allocation mixing the two owners' rows
    would also be refused for its asset. This one names only Boris's.
    """
    alice, boris = ledgers
    allocation = boris.lot_allocation(boris.received, boris.lot, Decimal(1))

    async with api_uow.owner_transaction(boris.owner) as session:
        await session.execute(insert(lot_allocations).values(allocation))
    with pytest.raises(IntegrityError) as refused:
        async with api_uow.owner_transaction(alice.owner) as session:
            await session.execute(
                insert(lot_allocations).values(
                    {**allocation, "id": new_id(), "owner_id": alice.owner}
                )
            )

    # Both keys refuse it; PostgreSQL reports whichever it checks first.
    assert violated_constraint(refused.value) in {
        "fk_lot_allocations_owner_id_movement_id_asset_id_movements",
        "fk_lot_allocations_owner_id_lot_id_asset_id_lots",
    }

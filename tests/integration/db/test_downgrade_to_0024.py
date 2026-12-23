"""Revision 0025 downgrades, whatever a re-extraction withdrew, and its upgrade runs
again."""

import hashlib
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from src.common.ids import OwnerId, new_id
from src.db.engine import create_database_engine
from src.db.errors import violated_constraint
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import WorkerDatabase

ISSUER = "https://identity.example/realms/portled"
CLAIMED_AT = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
ITEM_OBJECTS = text(
    """
    SELECT 'column ' || attname
           || CASE WHEN has_column_privilege(
                'portled_api', attrelid, attnum, 'INSERT')
              THEN ' insertable' ELSE '' END
           || CASE WHEN has_column_privilege(
                'portled_api', attrelid, attnum, 'UPDATE')
              THEN ' updatable' ELSE '' END
      FROM pg_attribute
     WHERE attrelid = 'portled.draft_items'::regclass
       AND attnum > 0 AND NOT attisdropped
    UNION ALL
    SELECT 'constraint ' || conname || ' ' || pg_get_constraintdef(oid)
      FROM pg_constraint
     WHERE conrelid = 'portled.draft_items'::regclass AND contype <> 'n'
    UNION ALL
    SELECT 'row security ' || relrowsecurity || ', forced ' || relforcerowsecurity
      FROM pg_class WHERE oid = 'portled.draft_items'::regclass
    ORDER BY 1
    """
)
ITEM = text(
    "INSERT INTO portled.draft_items (owner_id, id, job_id, attempt_id, seq, chunk_no,"
    " kind, fields, issues, candidates, status, decision, decided_revision)"
    " VALUES (:owner, :item, :job, :attempt, :seq, 1, 'operation', '{}', '[]', '[]',"
    " :status, :decision, :decided_revision)"
)
PARTNER = text(
    "UPDATE portled.draft_items SET decision_with_item_id = :partner WHERE id = :item"
)
STATUSES = text("SELECT status, decision FROM portled.draft_items ORDER BY seq")


async def item_objects(engine: AsyncEngine) -> list[str]:
    async with engine.connect() as connection:
        return list(await connection.scalars(ITEM_OBJECTS))


async def an_attempt(uow: UnitOfWork) -> tuple[OwnerId, dict[str, object]]:
    """An owner's claimed job, with one saved chunk and no draft items yet."""
    owner = OwnerId(new_id())
    ids: dict[str, object] = {
        name: new_id() for name in ("file", "job", "attempt", "chunk")
    }
    ids |= {
        "owner": owner,
        "subject": f"alice-{owner}",
        "issuer": ISSUER,
        "sha256": hashlib.sha256(b"a,b").digest(),
        "key": f"owners/{owner}/originals/{ids['file']}",
        "at": CLAIMED_AT,
    }
    async with uow.owner_transaction(owner) as session:
        for row in (
            (
                "INSERT INTO portled.users (id, identity_issuer, identity_subject)"
                " VALUES (:owner, :issuer, :subject)"
            ),
            (
                "INSERT INTO portled.stored_files (owner_id, id, sha256, size_bytes,"
                " storage_key, storage_state, original_filename, declared_content_type)"
                " VALUES (:owner, :file, :sha256, 3, :key, 'stored', 'a.csv',"
                " 'text/csv')"
            ),
            (
                "INSERT INTO portled.import_jobs (owner_id, id, job_type, file_id,"
                " stage, queued_at, next_claim_at)"
                " VALUES (:owner, :job, 'document_extraction', :file, 'queued', :at,"
                " :at)"
            ),
        ):
            await session.execute(text(row), ids)
    async with uow.system_transaction() as session:
        ids["lease"] = await session.scalar(
            text(
                "SELECT lease_id FROM portled.claim_extraction_job("
                "ARRAY['document_extraction'], 'controlled-1', :at, :expires_at,"
                " :sha256, 5)"
            ),
            {**ids, "expires_at": CLAIMED_AT + timedelta(seconds=90)},
        )
    async with uow.owner_transaction(owner) as session:
        for row in (
            (
                "INSERT INTO portled.import_attempts (owner_id, id, job_id,"
                " attempt_no, file_id, status, started_at, inference_location)"
                " VALUES (:owner, :attempt, :job, 1, :file, 'open', :at, 'local')"
            ),
            (
                "INSERT INTO portled.import_chunks (owner_id, id, attempt_id, chunk_no,"
                " digest, locator, result, lease_id, saved_at)"
                " VALUES (:owner, :chunk, :attempt, 1, :sha256, 'rows:1', '{}', :lease,"
                " :at)"
            ),
        ):
            await session.execute(text(row), ids)
    return owner, ids


async def test_the_downgrade_removes_the_re_extraction_and_the_upgrade_runs_again(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate("0024")
    engine = create_database_engine(unmigrated_database.settings_for("portled_api"))
    try:
        at_0024 = await item_objects(engine)
        unmigrated_database.migrate("0025")
        upgraded = await item_objects(engine)
        unmigrated_database.downgrade("0024")
        downgraded = await item_objects(engine)
        unmigrated_database.migrate("0025")
        upgraded_again = await item_objects(engine)
    finally:
        await engine.dispose()

    assert downgraded == at_0024
    assert upgraded == upgraded_again
    # Which revision an item has changed since is only ever inserted.
    assert {
        each for each in set(upgraded) - set(at_0024) if each.startswith("column")
    } == {"column changed_since_revision insertable"}


async def test_a_withdrawn_item_downgrades_to_what_it_was(
    unmigrated_database: WorkerDatabase,
) -> None:
    """Both legs of a pair, one of them withdrawn, and an undecided item."""
    unmigrated_database.migrate("0025")
    engine = create_database_engine(unmigrated_database.settings_for("portled_api"))
    try:
        uow = UnitOfWork(engine)
        owner, ids = await an_attempt(uow)
        first, second = new_id(), new_id()
        rows = [
            (first, 1, "withdrawn", "create", 1),
            (second, 2, "decided", "create", 1),
            (new_id(), 3, "withdrawn", None, None),
        ]
        names = ("item", "seq", "status", "decision", "decided_revision")
        async with uow.owner_transaction(owner) as session:
            await session.execute(
                ITEM, [{**ids, **dict(zip(names, row, strict=True))} for row in rows]
            )
            for leg, partner in ((first, second), (second, first)):
                await session.execute(PARTNER, {"item": leg, "partner": partner})

        unmigrated_database.downgrade("0024")

        async with uow.owner_transaction(owner) as session:
            found = [tuple(row) for row in await session.execute(STATUSES)]
        assert found == [
            ("decided", "create"),
            ("decided", "create"),
            ("pending", None),
        ]
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("status", "decision", "constraint"),
    [
        ("decided", None, "ck_draft_items_decided"),
        ("pending", "create", "ck_draft_items_decided"),
        ("changed", None, "ck_draft_items_status"),
    ],
)
async def test_any_other_item_keeps_its_status_in_step_with_its_decision(
    unmigrated_database: WorkerDatabase,
    status: str,
    decision: str | None,
    constraint: str,
) -> None:
    unmigrated_database.migrate("0025")
    engine = create_database_engine(unmigrated_database.settings_for("portled_api"))
    try:
        uow = UnitOfWork(engine)
        owner, ids = await an_attempt(uow)
        row = {
            "item": new_id(),
            "seq": 1,
            "status": status,
            "decision": decision,
            "decided_revision": None if decision is None else 1,
        }

        with pytest.raises(IntegrityError) as refusal:
            async with uow.owner_transaction(owner) as session:
                await session.execute(ITEM, {**ids, **row})

        assert violated_constraint(refusal.value) == constraint
    finally:
        await engine.dispose()

"""Upgrading to revision 0023 puts an import of revision 0022 at revision 1, and
leaves its draft item without edits or a decision.

The rows are written in SQL, as revision 0022 stores them, so later changes to the
completion never change what the upgrade starts from.
"""

import hashlib
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import text

from src.common.ids import OwnerId, new_id
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import WorkerDatabase

ISSUER = "https://identity.example/realms/portled"
CLAIMED_AT = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


async def draft_an_item(uow: UnitOfWork) -> OwnerId:
    """An owner's claimed job, with one saved chunk and one draft item of it."""
    owner = OwnerId(new_id())
    ids = {
        "owner": owner,
        "file": new_id(),
        "job": new_id(),
        "attempt": new_id(),
        "at": CLAIMED_AT,
        "subject": f"alice-{new_id()}",
        "issuer": ISSUER,
        "sha256": hashlib.sha256(b"a,b").digest(),
    }
    ids["key"] = f"owners/{owner}/originals/{ids['file']}"
    async with uow.owner_transaction(owner) as session:
        await session.execute(
            text(
                "INSERT INTO portled.users (id, identity_issuer, identity_subject)"
                " VALUES (:owner, :issuer, :subject)"
            ),
            ids,
        )
        await session.execute(
            text(
                "INSERT INTO portled.stored_files (owner_id, id, sha256, size_bytes,"
                " storage_key, storage_state, original_filename,"
                " declared_content_type)"
                " VALUES (:owner, :file, :sha256, 3, :key, 'stored', 'a.csv',"
                " 'text/csv')"
            ),
            ids,
        )
        await session.execute(
            text(
                "INSERT INTO portled.import_jobs (owner_id, id, job_type, file_id,"
                " stage, queued_at, next_claim_at)"
                " VALUES (:owner, :job, 'document_extraction', :file, 'queued',"
                " :at, :at)"
            ),
            ids,
        )
    async with uow.system_transaction() as session:
        ids["lease"] = (
            await session.execute(
                text(
                    "SELECT lease_id FROM portled.claim_extraction_job("
                    "ARRAY['document_extraction'], 'controlled-1', :at,"
                    " :expires_at, :token, 5)"
                ),
                {
                    "at": CLAIMED_AT,
                    "expires_at": CLAIMED_AT + timedelta(seconds=90),
                    "token": hashlib.sha256(b"token").digest(),
                },
            )
        ).scalar_one()
    async with uow.owner_transaction(owner) as session:
        await session.execute(
            text(
                "INSERT INTO portled.import_attempts (owner_id, id, job_id,"
                " attempt_no, file_id, status, started_at, inference_location)"
                " VALUES (:owner, :attempt, :job, 1, :file, 'open', :at, 'local')"
            ),
            ids,
        )
        await session.execute(
            text(
                "INSERT INTO portled.import_chunks (owner_id, attempt_id, chunk_no,"
                " digest, locator, result, lease_id, saved_at)"
                " VALUES (:owner, :attempt, 1, :sha256, 'rows:1', '{}', :lease, :at)"
            ),
            ids,
        )
        await session.execute(
            text(
                "INSERT INTO portled.draft_items (owner_id, job_id, attempt_id, seq,"
                " chunk_no, kind, fields, issues, candidates)"
                " VALUES (:owner, :job, :attempt, 1, 1, 'operation', '{}', '[]',"
                " '[]')"
            ),
            ids,
        )
    return owner


async def test_the_upgrade_starts_the_review_of_an_earlier_import(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate("0022")
    engine = create_database_engine(unmigrated_database.settings_for("portled_api"))
    try:
        uow = UnitOfWork(engine)
        owner = await draft_an_item(uow)

        unmigrated_database.migrate("0023")

        async with uow.owner_transaction(owner) as session:
            revision = await session.scalar(
                text("SELECT revision FROM portled.import_jobs")
            )
            found = await session.execute(
                text(
                    "SELECT edits, status, decision, decision_target_id,"
                    " decision_with_item_id, decision_reason, decided_revision,"
                    " adopt_as_opening FROM portled.draft_items"
                )
            )
            items = [tuple(row) for row in found]
    finally:
        await engine.dispose()

    assert revision == 1
    assert items == [({}, "pending", None, None, None, None, None, False)]

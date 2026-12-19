"""Upgrading to revision 0019 gives a lease of revision 0018 the duration its claim
granted, and an attempt of revision 0018 an external model, so consent is checked
for it.

The rows are written in SQL, as revision 0018 stores them, so later changes to the
claim never change what the upgrade starts from.
"""

import hashlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from src.common.ids import OwnerId, new_id
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import WorkerDatabase

ISSUER = "https://identity.example/realms/portled"
CLAIMED_AT = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
GRANTED = timedelta(seconds=90)


@pytest.fixture
def database(unmigrated_database: WorkerDatabase) -> WorkerDatabase:
    unmigrated_database.migrate("0018")
    return unmigrated_database


@pytest.fixture
async def engine(database: WorkerDatabase) -> AsyncIterator[AsyncEngine]:
    engine = create_database_engine(database.settings_for("portled_api"))
    yield engine
    await engine.dispose()


async def claim_a_job(uow: UnitOfWork) -> OwnerId:
    """An owner's queued job, claimed by revision 0018's function, with its attempt."""
    owner, file_id, job_id = OwnerId(new_id()), new_id(), new_id()
    async with uow.owner_transaction(owner) as session:
        await session.execute(
            text(
                "INSERT INTO portled.users (id, identity_issuer, identity_subject)"
                " VALUES (:owner, :issuer, :subject)"
            ),
            {"owner": owner, "issuer": ISSUER, "subject": f"alice-{new_id()}"},
        )
        await session.execute(
            text(
                "INSERT INTO portled.stored_files (owner_id, id, sha256, size_bytes,"
                " storage_key, storage_state, original_filename,"
                " declared_content_type)"
                " VALUES (:owner, :id, :sha256, 3, :key, 'stored', 'a.csv',"
                " 'text/csv')"
            ),
            {
                "owner": owner,
                "id": file_id,
                "sha256": hashlib.sha256(b"a,b").digest(),
                "key": f"owners/{owner}/originals/{file_id}",
            },
        )
        await session.execute(
            text(
                "INSERT INTO portled.import_jobs (owner_id, id, job_type, file_id,"
                " stage, queued_at, next_claim_at)"
                " VALUES (:owner, :id, 'document_extraction', :file, 'queued',"
                " :at, :at)"
            ),
            {"owner": owner, "id": job_id, "file": file_id, "at": CLAIMED_AT},
        )
    async with uow.system_transaction() as session:
        lease_id = (
            await session.execute(
                text(
                    "SELECT lease_id FROM portled.claim_extraction_job("
                    "ARRAY['document_extraction'], 'controlled-1', :at,"
                    " :expires_at, :token)"
                ),
                {
                    "at": CLAIMED_AT,
                    "expires_at": CLAIMED_AT + GRANTED,
                    "token": hashlib.sha256(b"token").digest(),
                },
            )
        ).scalar_one()
    async with uow.owner_transaction(owner) as session:
        await session.execute(
            text(
                "INSERT INTO portled.import_attempts (owner_id, id, job_id,"
                " attempt_no, file_id, status, started_at)"
                " VALUES (:owner, :id, :job, 1, :file, 'open', :at)"
            ),
            {
                "owner": owner,
                "id": new_id(),
                "job": job_id,
                "file": file_id,
                "at": CLAIMED_AT,
            },
        )
    assert lease_id is not None
    return owner


async def test_the_upgrade_keeps_what_each_lease_was_granted_and_checks_consent(
    database: WorkerDatabase, engine: AsyncEngine
) -> None:
    uow = UnitOfWork(engine)
    owner = await claim_a_job(uow)

    database.migrate("0019")

    async with uow.owner_transaction(owner) as session:
        durations = list(
            await session.scalars(
                text("SELECT duration_seconds FROM portled.job_leases")
            )
        )
        locations = list(
            await session.scalars(
                text("SELECT inference_location FROM portled.import_attempts")
            )
        )
    assert (durations, locations) == ([90], ["external"])

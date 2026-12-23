"""Upgrading to revision 0024 says of every earlier record that its owner entered
it, and of every earlier import that it isn't committed.

The rows are written in SQL, as revision 0023 stores them, so later changes to the
posting code never change what the upgrade starts from.
"""

import hashlib
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from src.common.ids import OwnerId, new_id
from src.db.engine import create_database_engine
from src.db.errors import violated_constraint
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import WorkerDatabase

ISSUER = "https://identity.example/realms/portled"
ROWS_AT_0023 = (
    (
        "INSERT INTO portled.users (id, identity_issuer, identity_subject)"
        " VALUES (:owner, :issuer, :subject)"
    ),
    (
        "INSERT INTO portled.institutions (owner_id, id, name, type, country_code)"
        " VALUES (:owner, :bank, 'Bank A', 'bank', 'GE')"
    ),
    (
        "INSERT INTO portled.accounts (owner_id, id, institution_id, kind, label,"
        " tracking_mode)"
        " VALUES (:owner, :account, :bank, 'term_deposit', 'Deposit', 'ledger')"
    ),
    (
        "INSERT INTO portled.assets (owner_id, id, asset_class, name, fiat_code)"
        " VALUES (:owner, :asset, 'fiat', 'Lari', 'GEL')"
    ),
    (
        "INSERT INTO portled.operations (owner_id, id, type, current_revision, status,"
        " occurred_on)"
        " VALUES (:owner, :operation, 'cash_in', 1, 'active', '2026-11-10')"
    ),
    (
        "INSERT INTO portled.operation_revisions (owner_id, operation_id, revision, kind,"
        " type, payload)"
        " VALUES (:owner, :operation, 1, 'original', 'cash_in', '{}')"
    ),
    (
        "INSERT INTO portled.balance_snapshots (owner_id, account_id, asset_id,"
        " observed_on, quantity, purpose, source)"
        " VALUES (:owner, :account, :asset, '2026-11-10', 5, 'statement', 'By hand')"
    ),
    (
        "INSERT INTO portled.deposit_terms (owner_id, id, account_id, effective_on, rate,"
        " rate_unit)"
        " VALUES (:owner, :terms, :account, '2026-11-10', 4, 'percent_per_year')"
    ),
    (
        "INSERT INTO portled.deposit_expected_payments (owner_id, terms_id, due_on,"
        " amount, currency_code, kind)"
        " VALUES (:owner, :terms, '2027-11-10', 80, 'GEL', 'interest')"
    ),
    (
        "INSERT INTO portled.stored_files (owner_id, id, sha256, size_bytes, storage_key,"
        " storage_state, original_filename, declared_content_type)"
        " VALUES (:owner, :file, :sha256, 3, :key, 'stored', 'a.csv', 'text/csv')"
    ),
    (
        "INSERT INTO portled.import_jobs (owner_id, id, job_type, file_id, stage,"
        " queued_at, next_claim_at)"
        " VALUES (:owner, :job, 'document_extraction', :file, 'review', now(), now())"
    ),
)
SOURCES = text(
    "SELECT revision.source_kind, revision.import_job_id, snapshot.source_kind,"
    " snapshot.import_job_id, terms.source_kind, payment.source, job.committed_at,"
    " job.commit_result"
    " FROM portled.operation_revisions AS revision, portled.balance_snapshots AS"
    " snapshot, portled.deposit_terms AS terms, portled.deposit_expected_payments AS"
    " payment, portled.import_jobs AS job"
)


async def record_at_0023(uow: UnitOfWork) -> tuple[OwnerId, dict[str, object]]:
    """One record of each kind that a later import can write, and an import."""
    owner = OwnerId(new_id())
    names = ("bank", "account", "asset", "operation", "terms", "file", "job")
    ids: dict[str, object] = {name: new_id() for name in names}
    ids |= {
        "owner": owner,
        "issuer": ISSUER,
        "subject": f"alice-{new_id()}",
        "sha256": hashlib.sha256(b"a,b").digest(),
        "key": f"owners/{owner}/originals/{ids['file']}",
    }
    async with uow.owner_transaction(owner) as session:
        for row in ROWS_AT_0023:
            named = {name: ids[name] for name in ids if f":{name}" in row}
            await session.execute(text(row), named)
    return owner, ids


async def test_every_earlier_record_is_its_owners_own(
    unmigrated_database: WorkerDatabase,
) -> None:
    unmigrated_database.migrate("0023")
    engine = create_database_engine(unmigrated_database.settings_for("portled_api"))
    try:
        uow = UnitOfWork(engine)
        owner, ids = await record_at_0023(uow)

        unmigrated_database.migrate("0024")

        async with uow.owner_transaction(owner) as session:
            [found] = await session.execute(SOURCES)
        assert tuple(found) == (
            *("manual", None),
            *("manual", None),
            *("manual", "manual"),
            *(None, None),
        )
        # From here on a record of an import names it, and one by hand names none.
        for source_kind, job in (("import", None), ("manual", ids["job"])):
            with pytest.raises(IntegrityError) as refusal:
                async with uow.owner_transaction(owner) as session:
                    await session.execute(
                        text(
                            "INSERT INTO portled.balance_snapshots (owner_id,"
                            " account_id, asset_id, observed_on, quantity, purpose,"
                            " source, source_kind, import_job_id)"
                            " VALUES (:owner, :account, :asset, '2026-11-11', 5,"
                            " 'statement', 'Statement', :source_kind, :job)"
                        ),
                        {
                            "owner": owner,
                            "account": ids["account"],
                            "asset": ids["asset"],
                            "source_kind": source_kind,
                            "job": job,
                        },
                    )
            assert (
                violated_constraint(refusal.value) == "ck_balance_snapshots_import_job"
            )
    finally:
        await engine.dispose()

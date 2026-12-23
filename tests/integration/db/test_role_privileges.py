"""Roles, ownership and the grant matrix."""

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import TextClause, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from src.catalog.tables import accounts
from src.db.engine import create_database_engine
from src.db.errors import sqlstate
from src.db.uow import UnitOfWork
from src.ledger.tables import lots, operations

if TYPE_CHECKING:
    from conftest import DatabaseServer, MakeLedger, PrivilegesOf, WorkerDatabase

ROLE_FLAGS = "SELECT rolname, rolsuper, rolbypassrls FROM pg_roles"
SIGNED_IN_ROLE = text(f"{ROLE_FLAGS} WHERE rolname = current_user")
# It can't sign in, so the catalog is the only way to read it.
RETIRED_WORKER_ROLE = text(f"{ROLE_FLAGS} WHERE rolname = 'portled_worker'")


async def flags_of(engine: AsyncEngine, query: TextClause) -> tuple[object, ...]:
    """Exact values, so a flag must be ``False``, not ``NULL``."""
    async with engine.connect() as connection:
        return tuple((await connection.execute(query)).one())


async def test_runtime_roles_are_not_privileged(api_engine: AsyncEngine) -> None:
    roles = [
        await flags_of(api_engine, SIGNED_IN_ROLE),
        await flags_of(api_engine, RETIRED_WORKER_ROLE),
    ]

    assert roles == [
        ("portled_api", False, False),
        ("portled_worker", False, False),
    ]


async def test_the_migrator_owns_schema_portled(api_engine: AsyncEngine) -> None:
    async with api_engine.connect() as connection:
        owner = await connection.scalar(
            text(
                "SELECT nspowner::regrole::text FROM pg_namespace WHERE nspname = 'portled'"
            )
        )

    assert owner == "portled_migrator"


async def test_the_api_has_exactly_the_documented_privileges(
    api_engine: AsyncEngine, privileges_of: PrivilegesOf
) -> None:
    assert await privileges_of(api_engine, "portled_api") == {
        "portled": "USAGE",
        "public": "USAGE",
        "portled.ref_countries": "SELECT",
        "portled.ref_currencies": "SELECT",
        "portled.users": "INSERT, SELECT, UPDATE",
        "portled.owner_settings": "INSERT, SELECT, UPDATE",
        "portled.institutions": "INSERT, SELECT, UPDATE",
        "portled.accounts": "INSERT, SELECT, UPDATE",
        "portled.account_currencies": "INSERT, SELECT, UPDATE",
        "portled.assets": "INSERT, SELECT, UPDATE",
        "portled.asset_identifiers": "DELETE, INSERT, SELECT, UPDATE",
        "portled.deposit_terms": "INSERT, SELECT, UPDATE",
        "portled.deposit_expected_payments": "DELETE, INSERT, SELECT",
        "portled.operations": "INSERT, SELECT",
        "portled.operations.type": "UPDATE",
        "portled.operations.current_revision": "UPDATE",
        "portled.operations.status": "UPDATE",
        "portled.operations.occurred_on": "UPDATE",
        "portled.operation_revisions": "INSERT, SELECT",
        "portled.movements": "INSERT, SELECT",
        "portled.movements.is_current": "UPDATE",
        "portled.operation_components": "INSERT, SELECT",
        "portled.operation_links": "INSERT, SELECT",
        "portled.operation_sources": "INSERT, SELECT",
        "portled.lots": "INSERT, SELECT",
        "portled.lots.cost_amount": "UPDATE",
        "portled.lots.cost_currency": "UPDATE",
        "portled.lots.fee_amount": "UPDATE",
        "portled.lots.cost_status": "UPDATE",
        "portled.lot_allocations": "INSERT, SELECT",
        "portled.balance_snapshots": "INSERT, SELECT",
        "portled.quotes": "INSERT, SELECT",
        "portled.idempotency_keys": "INSERT, SELECT, UPDATE",
        "portled.stored_files": "INSERT, SELECT, UPDATE",
        "portled.import_jobs": "INSERT, SELECT, UPDATE",
        "portled.job_leases": "INSERT, SELECT, UPDATE",
        "portled.import_attempts": "INSERT, SELECT, UPDATE",
        "portled.import_chunks": "INSERT, SELECT",
        "portled.document_fragments": "INSERT, SELECT",
        "portled.import_account_refs": "INSERT, SELECT",
        "portled.import_account_refs.mapped_account_id": "UPDATE",
        "portled.draft_items": "INSERT, SELECT",
        "portled.draft_items.issues": "UPDATE",
        "portled.draft_items.candidates": "UPDATE",
        "portled.draft_items.proposed_decision": "UPDATE",
        "portled.draft_items.edits": "UPDATE",
        "portled.draft_items.status": "UPDATE",
        "portled.draft_items.decision": "UPDATE",
        "portled.draft_items.decision_target_id": "UPDATE",
        "portled.draft_items.decision_with_item_id": "UPDATE",
        "portled.draft_items.decision_reason": "UPDATE",
        "portled.draft_items.decided_revision": "UPDATE",
        "portled.draft_items.adopt_as_opening": "UPDATE",
        "portled.evidence_refs": "INSERT, SELECT",
        "portled.evidence_links": "INSERT, SELECT",
        "public.alembic_version": "SELECT",
        "portled.current_owner_id()": "EXECUTE",
        "portled.auth_find_identity(text, text)": "EXECUTE",
        "portled.claim_extraction_job(text[], text, timestamp with time zone,"
        " timestamp with time zone, bytea, integer)": "EXECUTE",
        "portled.job_lease_for_token(bytea)": "EXECUTE",
    }


async def test_the_retired_worker_role_has_no_privileges(
    api_engine: AsyncEngine, privileges_of: PrivilegesOf
) -> None:
    """Only what PUBLIC gives every role. Without USAGE on schema portled, the
    function is out of its reach."""
    assert await privileges_of(api_engine, "portled_worker") == {
        "public": "USAGE",
        "portled.current_owner_id()": "EXECUTE",
    }


async def test_the_retired_worker_role_cannot_sign_in(
    database_server: DatabaseServer, worker_database: WorkerDatabase
) -> None:
    engine = create_database_engine(worker_database.settings_for("portled_worker"))
    with database_server.settled_worker_role() as role:
        try:
            with pytest.raises(DBAPIError) as refusal:
                async with engine.connect():
                    pass
        finally:
            await engine.dispose()

    assert not (role.can_login or role.has_password or role.can_connect)
    # 28P01 where the server checks a password, 28000 where it trusts the client.
    assert sqlstate(refusal.value) in {"28P01", "28000"}


def test_the_bootstrap_retires_the_worker_role_of_an_existing_cluster(
    database_server: DatabaseServer,
) -> None:
    """The bootstrap gave it a login, a password and CONNECT on portled until step
    3.1, and a rerun takes all three away."""
    before, after = database_server.rerun_the_role_bootstrap_over_the_bundled_worker()

    assert before.can_login and before.has_password and before.can_connect
    assert not (after.can_login or after.has_password or after.can_connect)


async def test_the_api_can_lock_ledger_rows_in_the_lock_order(
    api_uow: UnitOfWork, make_ledger: MakeLedger
) -> None:
    """``FOR NO KEY UPDATE`` needs UPDATE on at least one column of the table."""
    alice = await make_ledger("alice")

    async with api_uow.owner_transaction(alice.owner) as session:
        locked = [
            await session.scalar(
                select(table.c.id)
                .where(table.c.id == row)
                .with_for_update(key_share=True)
            )
            for table, row in (
                (operations, alice.transfer),
                (accounts, alice.sender),
                (lots, alice.lot),
            )
        ]

    assert locked == [alice.transfer, alice.sender, alice.lot]


async def test_keycloak_and_portled_cannot_reach_each_others_database(
    api_engine: AsyncEngine, worker_database: WorkerDatabase
) -> None:
    portled_roles = ["portled_migrator", "portled_api", "portled_worker"]
    async with api_engine.connect() as connection:
        reach = {
            (role, database): await connection.scalar(
                text("SELECT has_database_privilege(:role, :database, 'CONNECT')"),
                {"role": role, "database": database},
            )
            for role, database in [
                *((role, "keycloak") for role in portled_roles),
                ("keycloak", worker_database.name),
                ("keycloak", "keycloak"),
            ]
        }
        keycloak = (
            await connection.execute(
                text(
                    "SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb"
                    " FROM pg_roles WHERE rolname = 'keycloak'"
                )
            )
        ).one()

    assert reach == {
        **{(role, "keycloak"): False for role in portled_roles},
        ("keycloak", worker_database.name): False,
        ("keycloak", "keycloak"): True,
    }
    assert tuple(keycloak) == (False, False, False, False)

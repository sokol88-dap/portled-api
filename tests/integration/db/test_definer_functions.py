"""SECURITY DEFINER functions, found in the catalog so new ones fail until named."""

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from src.auth import repository
from src.auth.identity import AuthenticatedIdentity
from src.auth.service import user_for
from src.common.ids import new_id
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import PrivilegesOf

ISSUER = "https://identity.example/realms/portled"
CLAIM_EXTRACTION_JOB = (
    "portled.claim_extraction_job(text[],text,timestamp with time zone,"
    "timestamp with time zone,bytea,integer)"
)
JOB_LEASE_FOR_TOKEN = "portled.job_lease_for_token(bytea)"

# A NULL ACL means the defaults, which include PUBLIC (grantee 0).
DEFINER_FUNCTIONS = text(
    """
    SELECT oid::regprocedure::text,
           proowner::regrole::text,
           proconfig,
           ARRAY(SELECT CASE grantee WHEN 0 THEN 'PUBLIC' ELSE grantee::regrole::text END
                   FROM aclexplode(coalesce(proacl, acldefault('f', proowner)))
                  WHERE privilege_type = 'EXECUTE' AND grantee <> proowner
                  ORDER BY 1)
      FROM pg_proc
     WHERE pronamespace = 'portled'::regnamespace AND prosecdef
    """
)


@dataclass(frozen=True, slots=True)
class Hardening:
    owner: str
    settings: list[str]
    executors: list[str]


def auth_lookup(caller: str) -> Hardening:
    return Hardening(
        owner="portled_auth_lookup",
        settings=["search_path=pg_catalog, portled"],
        executors=[caller],
    )


JOB_DISPATCH = Hardening(
    owner="portled_job_dispatch",
    settings=["search_path=pg_catalog, portled"],
    executors=["portled_api"],
)


async def test_every_definer_function_is_hardened(api_engine: AsyncEngine) -> None:
    async with api_engine.connect() as connection:
        functions = {
            signature: Hardening(owner, settings, executors)
            for signature, owner, settings, executors in await connection.execute(
                DEFINER_FUNCTIONS
            )
        }

    assert functions == {
        "portled.auth_find_identity(text,text)": auth_lookup("portled_api"),
        "portled.auth_list_users()": auth_lookup("portled_migrator"),
        CLAIM_EXTRACTION_JOB: JOB_DISPATCH,
        JOB_LEASE_FOR_TOKEN: JOB_DISPATCH,
    }


@pytest.mark.parametrize(
    ("function", "returned"),
    [
        (
            CLAIM_EXTRACTION_JOB,
            "TABLE(job_id uuid, owner_id uuid, lease_id uuid, expired_lease_id uuid)",
        ),
        (JOB_LEASE_FOR_TOKEN, "TABLE(job_id uuid, owner_id uuid, lease_id uuid)"),
    ],
    ids=["claim", "lease-for-token"],
)
async def test_each_job_function_returns_the_job_its_owner_and_the_lease(
    api_engine: AsyncEngine, function: str, returned: str
) -> None:
    """The claim also names each expired lease it ended, for the API to log."""
    async with api_engine.connect() as connection:
        result = await connection.scalar(
            text(f"SELECT pg_get_function_result('{function}'::regprocedure)")
        )

    assert result == returned


async def test_job_lease_for_token_finds_no_lease_for_another_hash(
    api_uow: UnitOfWork,
) -> None:
    async with api_uow.system_transaction() as session:
        found = (
            await session.execute(
                text("SELECT * FROM portled.job_lease_for_token(:token_sha256)"),
                {"token_sha256": hashlib.sha256(b"no such token").digest()},
            )
        ).all()

    assert found == []


async def test_the_dispatch_role_reaches_only_what_its_functions_read_and_write(
    api_engine: AsyncEngine, privileges_of: PrivilegesOf
) -> None:
    """Column by column: it reads no whole job, no lease's holder, and no attempt's
    versions."""
    claim = (
        "portled.claim_extraction_job(text[], text, timestamp with time zone,"
        " timestamp with time zone, bytea, integer)"
    )
    assert await privileges_of(api_engine, "portled_job_dispatch") == {
        "portled": "USAGE",
        "public": "USAGE",
        "portled.import_jobs.id": "SELECT",
        "portled.import_jobs.owner_id": "SELECT",
        "portled.import_jobs.job_type": "SELECT",
        "portled.import_jobs.next_claim_at": "SELECT",
        "portled.import_jobs.current_attempt_id": "SELECT",
        "portled.import_jobs.stage": "SELECT, UPDATE",
        "portled.import_jobs.current_lease_id": "SELECT, UPDATE",
        "portled.import_jobs.technical_failures": "SELECT, UPDATE",
        "portled.import_jobs.last_failure_code": "UPDATE",
        "portled.import_jobs.failure_reason": "UPDATE",
        "portled.import_jobs.failure_detail": "UPDATE",
        "portled.job_leases.owner_id": "INSERT, SELECT",
        "portled.job_leases.id": "INSERT, SELECT",
        "portled.job_leases.job_id": "INSERT, SELECT",
        "portled.job_leases.token_sha256": "INSERT, SELECT",
        "portled.job_leases.holder": "INSERT",
        "portled.job_leases.claimed_at": "INSERT",
        "portled.job_leases.expires_at": "INSERT, SELECT",
        "portled.job_leases.duration_seconds": "INSERT",
        "portled.job_leases.progressed": "SELECT",
        "portled.job_leases.ended_at": "SELECT, UPDATE",
        "portled.job_leases.end_reason": "UPDATE",
        "portled.import_attempts.owner_id": "SELECT",
        "portled.import_attempts.id": "SELECT",
        "portled.import_attempts.status": "SELECT, UPDATE",
        "portled.current_owner_id()": "EXECUTE",
        claim: "EXECUTE",
        "portled.job_lease_for_token(bytea)": "EXECUTE",
    }


async def test_auth_list_users_returns_identities_and_statuses(
    api_engine: AsyncEngine,
) -> None:
    async with api_engine.connect() as connection:
        result = await connection.scalar(
            text("SELECT pg_get_function_result('portled.auth_list_users'::regproc)")
        )

    assert result == (
        "TABLE(user_id uuid, identity_issuer text, identity_subject text,"
        " legacy_login text, status text, created_at timestamp with time zone,"
        " disabled_at timestamp with time zone)"
    )


async def test_auth_find_identity_matches_only_the_exact_issuer_and_subject(
    api_uow: UnitOfWork,
) -> None:
    """It can't be used to list users: no pattern, prefix or case matches."""
    subject = f"Alice-{new_id()}"
    alice = await user_for(
        api_uow,
        AuthenticatedIdentity(
            ISSUER, subject, frozenset({"portled-user"}), "portled-swagger"
        ),
    )
    candidates = [
        (ISSUER, subject),
        (ISSUER, subject.lower()),
        (ISSUER, f"{subject[:-1]}_"),
        (ISSUER, f"{subject[:6]}%"),
        (f"{ISSUER}/", subject),
        (ISSUER.upper(), subject),
    ]

    async with api_uow.system_transaction() as session:
        found = [
            await repository.find_user(session, issuer, candidate)
            for issuer, candidate in candidates
        ]

    assert [user and user.user_id for user in found] == [alice] + [None] * 5


async def test_the_lookup_role_can_neither_create_objects_nor_read_whole_tables(
    api_engine: AsyncEngine,
) -> None:
    async with api_engine.connect() as connection:
        privileges = (
            await connection.execute(
                text(
                    "SELECT has_schema_privilege('portled_auth_lookup', 'portled', 'CREATE'),"
                    " has_table_privilege('portled_auth_lookup', 'portled.users', 'SELECT'),"
                    " has_table_privilege("
                    "   'portled_auth_lookup', 'portled.owner_settings', 'SELECT')"
                )
            )
        ).one()

    assert tuple(privileges) == (False, False, False)

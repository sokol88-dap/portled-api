"""Ten extractors claim five jobs at once over real HTTP: each job is leased exactly
once, and five claims find nothing.

Each racer is a thread, and a barrier releases them together. The race runs 20 times
and checks only the end state (docs/testing.md#concurrency-tests).
"""

import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING
from uuid import UUID

import httpx2
import pytest
from sqlalchemy import func, select

from src.api.app import create_app
from src.common.clock import FixedClock
from src.common.ids import OwnerId
from src.config import ApiSettings
from src.db.uow import UnitOfWork
from src.imports.tables import job_leases
from support.controlled_extractor import ControlledExtractor

if TYPE_CHECKING:
    from conftest import IdentityProvider, MakeUser, Serve, UploadDirectly

STATEMENT = b"date,amount\n2026-11-30,20.00\n"
RACES = 20
JOBS = 5
CLAIMERS = 10


def claim_at_once(base_url: str, token: str) -> list[httpx2.Response]:
    barrier = threading.Barrier(CLAIMERS)

    def claim(claimer: int) -> httpx2.Response:
        with httpx2.Client(base_url=base_url) as http:
            extractor = ControlledExtractor(http, token, instance_id=f"racer-{claimer}")
            barrier.wait()
            return extractor.claim()

    with ThreadPoolExecutor(CLAIMERS) as racers:
        racing = [racers.submit(claim, claimer) for claimer in range(CLAIMERS)]
        return [racer.result() for racer in racing]


async def leases_by_job(uow: UnitOfWork, owner: OwnerId) -> dict[UUID, int]:
    async with uow.owner_transaction(owner) as session:
        found = await session.execute(
            select(job_leases.c.job_id, func.count()).group_by(job_leases.c.job_id)
        )
        return {job_id: count for job_id, count in found}


@pytest.mark.usefixtures("empty_queue")
async def test_ten_claims_for_five_jobs_lease_each_job_exactly_once(
    api_settings: ApiSettings,
    clock: FixedClock,
    identity_provider: IdentityProvider,
    make_user: MakeUser,
    upload_directly: UploadDirectly,
    api_uow: UnitOfWork,
    serve: Serve,
) -> None:
    owner = await make_user("alice")
    token = identity_provider.service_token()
    queued: set[UUID] = set()

    with serve(create_app(api_settings, clock)) as base_url:
        for race in range(RACES):
            jobs = {await upload_directly(owner, STATEMENT) for _ in range(JOBS)}
            queued |= jobs

            responses = claim_at_once(base_url, token)

            statuses = sorted(response.status_code for response in responses)
            assert statuses == [200] * JOBS + [204] * (CLAIMERS - JOBS), race
            claimed = [
                UUID(response.json()["job_id"])
                for response in responses
                if response.status_code == 200
            ]
            assert sorted(claimed) == sorted(jobs), race

    assert await leases_by_job(api_uow, owner) == dict.fromkeys(queued, 1)

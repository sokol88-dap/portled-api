"""A16 (spec §8): the extraction service offline, and recovery. Today is 1 December
2026, and the test clock moves 180 days on.

While no extractor runs, readiness and accounting requests work, uploads are
accepted and stay queued with no technical failure counted, and originals download.
An extractor that starts afterwards claims every job, and its URL works. Running two
extractors to review is step 3.5's part.
"""

from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from src.common.clock import FixedClock
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from src.imports.tables import import_jobs
from support.controlled_extractor import ControlledExtractor

if TYPE_CHECKING:
    from conftest import IdentityProvider

IMPORTS = "/api/v1/imports"
ME = "/api/v1/auth/me"
ACCOUNTS = "/api/v1/accounts"
POSITIONS = "/api/v1/positions"
SIX_MONTHS = timedelta(days=180)
STATEMENTS = {
    "alice": b"date,description,amount,currency\n2026-11-30,Interest,20.00,GEL\n",
    "boris": b"date,description,amount,currency\n2026-11-30,Fee,-2.00,USD\n",
}
WALLET = {"kind": "wallet", "label": "Wallet", "tracking_mode": "ledger"}


@pytest.fixture
def owners(identity_provider: IdentityProvider) -> dict[str, dict[str, str]]:
    return {name: identity_provider.bearer(name) for name in STATEMENTS}


async def technical_failures(
    client: TestClient, uow: UnitOfWork, headers: dict[str, str], import_id: str
) -> int:
    owner = OwnerId(UUID(client.get(ME, headers=headers).json()["id"]))
    async with uow.owner_transaction(owner) as session:
        failures: int = (
            await session.execute(
                select(import_jobs.c.technical_failures).where(
                    import_jobs.c.id == UUID(import_id)
                )
            )
        ).scalar_one()
    return failures


def upload(client: TestClient, headers: dict[str, str], content: bytes) -> str:
    response = client.post(
        IMPORTS, files={"file": ("statement.csv", content)}, headers=headers
    )
    assert response.status_code == 202, response.text
    import_id: str = response.json()["import_id"]
    return import_id


def test_without_an_extractor_uploads_stay_queued_and_originals_download(
    client: TestClient, clock: FixedClock, owners: dict[str, dict[str, str]]
) -> None:
    uploaded = {
        name: upload(client, headers, STATEMENTS[name])
        for name, headers in owners.items()
    }

    clock.advance(SIX_MONTHS)

    assert client.get("/health/ready").status_code == 200
    for name, headers in owners.items():
        import_id = uploaded[name]
        found = client.get(f"{IMPORTS}/{import_id}", headers=headers).json()
        original = client.get(f"{IMPORTS}/{import_id}/file", headers=headers)
        assert (found["stage"], found["failure_reason"]) == ("queued", None), name
        assert (original.status_code, original.content) == (200, STATEMENTS[name])


def test_without_an_extractor_accounting_requests_work_and_uploads_are_accepted(
    client: TestClient, clock: FixedClock, owners: dict[str, dict[str, str]]
) -> None:
    clock.advance(SIX_MONTHS)

    for name, headers in owners.items():
        account = client.post(ACCOUNTS, json=WALLET, headers=headers)
        positions = client.get(
            POSITIONS, params={"as_of": "2027-05-30"}, headers=headers
        )
        import_id = upload(client, headers, STATEMENTS[name])
        assert (account.status_code, positions.status_code) == (201, 200), name
        found = client.get(f"{IMPORTS}/{import_id}", headers=headers).json()
        assert (found["stage"], found["queued_at"]) == (
            "queued",
            "2027-05-30T09:00:00Z",
        )


@pytest.mark.usefixtures("empty_queue")
async def test_after_180_days_without_an_extractor_every_job_is_claimed_unharmed(
    client: TestClient,
    clock: FixedClock,
    owners: dict[str, dict[str, str]],
    identity_provider: IdentityProvider,
    api_uow: UnitOfWork,
) -> None:
    """Nothing counts a failure while no extractor runs, and a URL is made only at
    the claim, so it works however long the job waited."""
    uploaded = {
        name: upload(client, headers, STATEMENTS[name])
        for name, headers in owners.items()
    }

    clock.advance(SIX_MONTHS)

    for name, headers in owners.items():
        found = client.get(f"{IMPORTS}/{uploaded[name]}", headers=headers).json()
        failures = await technical_failures(client, api_uow, headers, uploaded[name])
        assert (found["stage"], failures) == ("queued", 0), name
    extractor = ControlledExtractor(client, identity_provider.service_token())
    downloaded = {}
    for _ in owners:
        assert extractor.claim().status_code == 200
        assert extractor.claimed is not None
        downloaded[extractor.claimed["job_id"]] = extractor.download()
    assert downloaded == {uploaded[name]: STATEMENTS[name] for name in owners}


@pytest.mark.usefixtures("empty_queue")
async def test_a_lease_left_at_shutdown_costs_one_failure_however_long_the_wait(
    client: TestClient,
    clock: FixedClock,
    owners: dict[str, dict[str, str]],
    identity_provider: IdentityProvider,
    api_uow: UnitOfWork,
) -> None:
    """The extractor stopped while it held the job, and starts again 180 days on."""
    alice = owners["alice"]
    import_id = upload(client, alice, STATEMENTS["alice"])
    stopped = ControlledExtractor(client, identity_provider.service_token())
    stopped.claim()

    clock.advance(SIX_MONTHS)

    found = client.get(f"{IMPORTS}/{import_id}", headers=alice).json()
    restarted = ControlledExtractor(
        client, identity_provider.service_token(), instance_id="controlled-2"
    )
    claimed = restarted.claim()
    assert found["stage"] == "queued"
    assert (claimed.status_code, claimed.json()["job_id"]) == (200, import_id)
    assert await technical_failures(client, api_uow, alice, import_id) == 1
    assert restarted.download() == STATEMENTS["alice"]

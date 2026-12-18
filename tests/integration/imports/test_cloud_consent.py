"""Cloud processing consent at the claim, the heartbeat and the URL renewal: an
extractor with an external model never gets, or goes on with, a job whose owner
hasn't allowed it, and no URL is made for one
(docs/import-pipeline.md#cloud-processing-consent)."""

from collections.abc import Callable
from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from src.common.ids import OwnerId
from src.config import ObjectStoreSettings
from src.db.uow import UnitOfWork
from src.imports.object_store import (
    OriginalStore,
    PresignedUrl,
    S3OriginalStore,
    originals_prefix,
)
from src.imports.tables import import_attempts, job_leases
from support.contract import response_violations
from support.controlled_extractor import ControlledExtractor

if TYPE_CHECKING:
    from conftest import IdentityProvider, OpenClient

pytestmark = pytest.mark.usefixtures("empty_queue")

IMPORTS = "/api/v1/imports"
ME = "/api/v1/auth/me"
SETTINGS = "/api/v1/settings"
STATEMENT = b"date,amount\n2026-11-30,20.00\n"
REFUSALS_PER_CLAIM = 10


def uploaded(client: TestClient, headers: dict[str, str]) -> str:
    response = client.post(
        IMPORTS, files={"file": ("statement.csv", STATEMENT)}, headers=headers
    )
    assert response.status_code == 202, response.text
    import_id: str = response.json()["import_id"]
    return import_id


def allow_cloud_processing(client: TestClient, headers: dict[str, str]) -> None:
    response = client.patch(
        SETTINGS, json={"allow_cloud_processing": True}, headers=headers
    )
    assert response.status_code == 200, response.text


def owner_of(client: TestClient, headers: dict[str, str]) -> OwnerId:
    return OwnerId(UUID(client.get(ME, headers=headers).json()["id"]))


def import_of(
    client: TestClient, headers: dict[str, str], import_id: str
) -> tuple[str, str | None]:
    found = client.get(f"{IMPORTS}/{import_id}", headers=headers).json()
    return found["stage"], found["failure_reason"]


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def boris(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("boris")


@pytest.fixture
def presigned() -> list[str]:
    """The keys the app presigned a URL for."""
    return []


@pytest.fixture
def client(
    open_client: OpenClient,
    object_store: ObjectStoreSettings,
    presigned: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> TestClient:
    store: OriginalStore = S3OriginalStore(object_store)
    sign = store.presign_get

    def recorded(key: str, expires_in: timedelta) -> PresignedUrl:
        presigned.append(key)
        return sign(key, expires_in)

    monkeypatch.setattr(store, "presign_get", recorded)
    return open_client(original_store=store)


def external(
    client: TestClient, identity_provider: IdentityProvider
) -> ControlledExtractor:
    return ControlledExtractor(
        client, identity_provider.service_token(), inference_location="external"
    )


async def test_an_external_claim_fails_a_job_without_consent_and_returns_the_next(
    client: TestClient,
    identity_provider: IdentityProvider,
    alice: dict[str, str],
    boris: dict[str, str],
    presigned: list[str],
    api_uow: UnitOfWork,
) -> None:
    refused = uploaded(client, alice)
    allow_cloud_processing(client, boris)
    allowed = uploaded(client, boris)

    response = external(client, identity_provider).claim()

    assert response.status_code == 200
    assert response.json()["job_id"] == allowed
    assert response.json()["processing"] == {"external_inference_allowed": True}
    assert import_of(client, alice, refused) == ("failed", "cloud_processing_disabled")
    assert import_of(client, boris, allowed) == ("reading", None)
    boris_owner = owner_of(client, boris)
    assert [key.startswith(originals_prefix(boris_owner)) for key in presigned] == [
        True
    ]
    async with api_uow.owner_transaction(owner_of(client, alice)) as session:
        [lease] = (
            await session.execute(
                select(
                    job_leases.c.ended_at,
                    job_leases.c.end_reason,
                    job_leases.c.attempt_id,
                ).where(job_leases.c.job_id == UUID(refused))
            )
        ).all()
        attempts = list(
            await session.scalars(
                select(import_attempts.c.id).where(
                    import_attempts.c.job_id == UUID(refused)
                )
            )
        )
    assert (lease.ended_at is not None, lease.end_reason, lease.attempt_id) == (
        True,
        "failed",
        None,
    )
    assert attempts == []


def test_a_local_claim_gets_a_job_without_consent(
    client: TestClient, identity_provider: IdentityProvider, alice: dict[str, str]
) -> None:
    import_id = uploaded(client, alice)

    response = ControlledExtractor(client, identity_provider.service_token()).claim()

    assert response.status_code == 200
    assert response.json()["job_id"] == import_id
    assert response.json()["processing"] == {"external_inference_allowed": False}


def test_consent_given_after_the_upload_is_honoured(
    client: TestClient, identity_provider: IdentityProvider, alice: dict[str, str]
) -> None:
    """The claim reads the owner's setting now, not as it was at the upload."""
    import_id = uploaded(client, alice)
    allow_cloud_processing(client, alice)

    response = external(client, identity_provider).claim()

    assert response.status_code == 200
    assert response.json()["job_id"] == import_id


def test_a_claim_refuses_at_most_ten_jobs_then_answers_204(
    client: TestClient,
    identity_provider: IdentityProvider,
    alice: dict[str, str],
    presigned: list[str],
) -> None:
    import_ids = [uploaded(client, alice) for _ in range(REFUSALS_PER_CLAIM + 1)]

    response = external(client, identity_provider).claim()

    assert response.status_code == 204
    stages = [import_of(client, alice, import_id)[0] for import_id in import_ids]
    assert stages == ["failed"] * REFUSALS_PER_CLAIM + ["queued"]
    assert presigned == []
    local = ControlledExtractor(client, identity_provider.service_token()).claim()
    assert local.json()["job_id"] == import_ids[-1]


def test_a_refusal_is_logged_with_its_job_only(
    client: TestClient,
    identity_provider: IdentityProvider,
    alice: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    import_id = uploaded(client, alice)

    with caplog.at_level("INFO", logger="src.imports"):
        external(client, identity_provider).claim()

    assert [
        (record.getMessage(), str(getattr(record, "job_id", None)))
        for record in caplog.records
        if record.getMessage().startswith("job.")
    ] == [("job.consent_refused", import_id), ("job.claim_empty", "None")]


def set_cloud_processing(
    client: TestClient, headers: dict[str, str], *, allowed: bool
) -> None:
    response = client.patch(
        SETTINGS, json={"allow_cloud_processing": allowed}, headers=headers
    )
    assert response.status_code == 200, response.text


WORK_GOING_ON: dict[
    str, tuple[Callable[[ControlledExtractor], httpx2.Response], str]
] = {
    "heartbeat": (lambda x: x.heartbeat(), "/jobs/{job_id}/heartbeat"),
    "renewal": (lambda x: x.renew_url(), "/jobs/{job_id}/download-url"),
}


@pytest.mark.parametrize(
    ("send", "path"), WORK_GOING_ON.values(), ids=WORK_GOING_ON.keys()
)
async def test_a_withdrawal_during_an_external_lease_fails_the_job_at_its_next_request(
    client: TestClient,
    identity_provider: IdentityProvider,
    alice: dict[str, str],
    api_uow: UnitOfWork,
    caplog: pytest.LogCaptureFixture,
    send: Callable[[ControlledExtractor], httpx2.Response],
    path: str,
) -> None:
    import_id = uploaded(client, alice)
    allow_cloud_processing(client, alice)
    extractor = external(client, identity_provider)
    extractor.claim()
    set_cloud_processing(client, alice, allowed=False)

    with caplog.at_level("INFO", logger="src.imports"):
        response = send(extractor)

    assert (response.status_code, response.json()["error"]["reason"]) == (
        409,
        "cloud_processing_disabled",
    )
    assert response_violations(path, "post", response) == []
    assert import_of(client, alice, import_id) == (
        "failed",
        "cloud_processing_disabled",
    )
    async with api_uow.owner_transaction(owner_of(client, alice)) as session:
        lease = (
            await session.execute(
                select(job_leases.c.end_reason).where(
                    job_leases.c.job_id == UUID(import_id)
                )
            )
        ).scalar_one()
        attempt = (
            await session.execute(
                select(import_attempts.c.status).where(
                    import_attempts.c.job_id == UUID(import_id)
                )
            )
        ).scalar_one()
    assert (lease, attempt) == ("failed", "failed")
    after = extractor.heartbeat().json()["error"]
    assert (after["reason"], after["lease_status"]) == ("lease_lost", "failed")
    assert [
        (record.getMessage(), str(getattr(record, "job_id", None)))
        for record in caplog.records
        if record.getMessage().startswith("job.")
    ] == [("job.consent_refused", import_id)]


def test_a_local_extractor_goes_on_and_hears_the_owners_current_consent(
    client: TestClient, identity_provider: IdentityProvider, alice: dict[str, str]
) -> None:
    uploaded(client, alice)
    extractor = ControlledExtractor(client, identity_provider.service_token())
    extractor.claim()

    before = extractor.heartbeat().json()["external_inference_allowed"]
    set_cloud_processing(client, alice, allowed=True)
    allowed = extractor.heartbeat().json()["external_inference_allowed"]
    set_cloud_processing(client, alice, allowed=False)
    withdrawn = extractor.heartbeat()
    renewed = extractor.renew_url()

    assert (before, allowed) == (False, True)
    assert (withdrawn.status_code, withdrawn.json()["external_inference_allowed"]) == (
        200,
        False,
    )
    assert renewed.status_code == 200

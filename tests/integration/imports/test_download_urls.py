"""``POST /jobs/{id}/download-url``: a new presigned URL for the job's one original,
only while the lease is live, and never outliving it
(docs/import-pipeline.md#jobs-leases-and-retries).

An assertion compares values taken out of a URL, never the URL: a failing assert
prints what it compares, and a presigned URL is a credential.
"""

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit, urlunsplit
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from src.common.clock import FixedClock
from src.common.ids import OwnerId
from src.config import ApiSettings, JobSettings
from src.db.uow import UnitOfWork
from src.imports.tables import job_leases
from src.logging import JsonFormatter
from support.contract import response_violations
from support.controlled_extractor import ControlledExtractor, quiet_http_client

if TYPE_CHECKING:
    from conftest import IdentityProvider, OpenClient

pytestmark = pytest.mark.usefixtures("empty_queue")

IMPORTS = "/api/v1/imports"
ME = "/api/v1/auth/me"
RENEW = ("/jobs/{job_id}/download-url", "post")
STATEMENT = b"date,amount\n2026-11-30,20.00\n"
START = datetime.fromisoformat("2026-12-01T09:00:00+00:00")


def uploaded(
    client: TestClient, headers: dict[str, str], content: bytes = STATEMENT
) -> str:
    response = client.post(
        IMPORTS, files={"file": ("statement.csv", content)}, headers=headers
    )
    assert response.status_code == 202, response.text
    import_id: str = response.json()["import_id"]
    return import_id


def owner_of(client: TestClient, headers: dict[str, str]) -> OwnerId:
    return OwnerId(UUID(client.get(ME, headers=headers).json()["id"]))


def query_of(download: dict[str, Any]) -> dict[str, list[str]]:
    return parse_qs(urlsplit(str(download["url"])).query)


def url_seconds(download: dict[str, Any]) -> int:
    [seconds] = query_of(download)["X-Amz-Expires"]
    return int(seconds)


def url_expiry(download: dict[str, Any]) -> datetime:
    """When the store stops taking the URL: its signature's date plus its life."""
    [signed_at] = query_of(download)["X-Amz-Date"]
    return datetime.strptime(signed_at, "%Y%m%dT%H%M%S%z") + timedelta(
        seconds=url_seconds(download)
    )


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def extractor(
    client: TestClient, identity_provider: IdentityProvider
) -> ControlledExtractor:
    return ControlledExtractor(client, identity_provider.service_token())


def test_a_renewed_url_reads_the_original(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    clock: FixedClock,
) -> None:
    uploaded(client, alice)
    extractor.claim()
    clock.advance(timedelta(seconds=60))

    response = extractor.renew_url()

    assert response.status_code == 200
    assert response_violations(*RENEW, response) == []
    assert extractor.download() == STATEMENT


async def test_a_renewal_extends_the_lease_from_now(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    clock: FixedClock,
    api_uow: UnitOfWork,
) -> None:
    import_id = uploaded(client, alice)
    extractor.claim()
    clock.advance(timedelta(seconds=100))

    extractor.renew_url()

    async with api_uow.owner_transaction(owner_of(client, alice)) as session:
        expires_at = await session.scalar(
            select(job_leases.c.expires_at).where(
                job_leases.c.job_id == UUID(import_id)
            )
        )
    assert expires_at == START + timedelta(seconds=220)


def test_a_renewal_after_expiry_gets_no_url(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    clock: FixedClock,
) -> None:
    uploaded(client, alice)
    claimed = extractor.claim().json()
    clock.advance(timedelta(seconds=120))

    response = extractor.renew_url()

    assert (response.status_code, response.json()["error"]["reason"]) == (
        409,
        "lease_lost",
    )
    assert "url" not in response.text
    assert extractor.claimed == claimed


@pytest.mark.parametrize(
    ("presign_seconds", "lease_seconds", "expected_seconds"),
    [(300, 120, 119), (60, 120, 60), (300, 30, 29)],
    ids=["lease-shorter", "presign-limit-shorter", "short-lease"],
)
def test_a_renewed_url_never_outlives_the_renewed_lease(
    open_client: OpenClient,
    api_settings: ApiSettings,
    identity_provider: IdentityProvider,
    alice: dict[str, str],
    clock: FixedClock,
    presign_seconds: int,
    lease_seconds: int,
    expected_seconds: int,
) -> None:
    """A second short of the lease: SigV4 dates a signature to the second."""
    store = api_settings.object_store.model_copy(
        update={"presign_seconds": presign_seconds}
    )
    client = open_client(
        api_settings.model_copy(
            update={
                "object_store": store,
                "jobs": JobSettings(lease_seconds=lease_seconds),
            }
        )
    )
    uploaded(client, alice)
    extractor = ControlledExtractor(client, identity_provider.service_token())
    extractor.claim()
    clock.advance(timedelta(seconds=lease_seconds // 2))

    download = extractor.renew_url().json()

    assert url_seconds(download) == expected_seconds
    assert datetime.fromisoformat(download["expires_at"]) == url_expiry(download)


def test_a_renewed_url_reads_only_its_own_object(
    client: TestClient,
    identity_provider: IdentityProvider,
    extractor: ControlledExtractor,
) -> None:
    """Signed for one key: the same signature on another owner's or another file's
    key is refused."""
    owner = identity_provider.bearer()
    uploaded(client, owner)
    uploaded(client, owner, b"date,amount\n2026-11-30,30.00\n")
    extractor.claim()
    other = ControlledExtractor(
        client, identity_provider.service_token(), instance_id="controlled-2"
    )
    other.claim()
    assert extractor.claimed is not None and other.claimed is not None
    url = urlsplit(str(extractor.renew_url().json()["url"]))
    other_path = urlsplit(str(other.claimed["document"]["download"]["url"])).path

    with quiet_http_client():
        response = httpx2.get(urlunsplit(url._replace(path=other_path)))

    assert response.status_code in {400, 403}


def test_no_log_line_holds_a_renewed_url_or_the_token(
    client: TestClient,
    alice: dict[str, str],
    extractor: ControlledExtractor,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every logger at DEBUG, except the two that log a URL or a signature
    (docs/testing.md#object-store)."""
    uploaded(client, alice)
    token = extractor.claim().json()["lease"]["token"]
    caplog.set_level(logging.WARNING, logger="httpx2")
    caplog.set_level(logging.WARNING, logger="botocore.auth")
    # Last: it sets the capturing handler's level too.
    caplog.set_level(logging.DEBUG)

    download = extractor.renew_url().json()
    extractor.download()

    [signature] = query_of(download)["X-Amz-Signature"]
    secrets = [token, download["url"], signature]
    assert any(record.levelno == logging.DEBUG for record in caplog.records)
    lines = "\n".join(JsonFormatter().format(record) for record in caplog.records)
    # Booleans only: a failing assert shows what it compares.
    assert [secret in caplog.text for secret in secrets] == [False] * 3
    assert [secret in lines for secret in secrets] == [False] * 3

"""A16 (spec §8): the extraction service offline, and recovery. Today is 1 December
2026, and the test clock moves 180 days on.

Covers the offline part: while no extractor runs, readiness and accounting requests
work, uploads are accepted and stay queued, and originals download. Extractors that
start afterwards (steps 3.4, 3.5) are not covered yet.
"""

from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from src.common.clock import FixedClock

if TYPE_CHECKING:
    from conftest import IdentityProvider

IMPORTS = "/api/v1/imports"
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

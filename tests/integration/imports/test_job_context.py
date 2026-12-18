"""``GET /jobs/{id}/context``: the job's owner's catalog, read under that owner's
row policies, and the upload's hints. Nothing of another owner's, and no balances
or operations (docs/import-pipeline.md#jobs-leases-and-retries, A12)."""

from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, event
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.util import await_

from src.auth.identity import ServiceCaller
from src.catalog import service as catalog_service
from src.catalog.schemas import NewAccount, NewInstitution
from src.common.clock import FixedClock
from src.db.uow import UnitOfWork
from src.imports import jobs
from src.imports.core.retries import RetryPolicy
from src.imports.internal_schemas import ClaimRequest
from src.imports.jobs import JobQueue, LeaseTerms
from src.imports.object_store import OriginalStore
from support.contract import response_violations
from support.controlled_extractor import ControlledExtractor, extractor_info

if TYPE_CHECKING:
    from conftest import IdentityProvider, MakeUser, UploadDirectly

pytestmark = pytest.mark.usefixtures("empty_queue")

IMPORTS = "/api/v1/imports"
INSTITUTIONS = "/api/v1/institutions"
ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
CONTEXT = ("/jobs/{job_id}/context", "get")
STATEMENT = b"date,amount\n2026-11-30,20.00\n"
CATALOGS: dict[str, dict[str, dict[str, Any]]] = {
    "alice": {
        "institution": {"name": "Bank A", "type": "bank", "country": "GE"},
        "account": {
            "kind": "bank",
            "label": "Alice's current account",
            "tracking_mode": "ledger",
            "currencies": ["GEL", "USD"],
        },
        "asset": {
            "class": "security",
            "name": "Share S",
            "identifiers": [{"scheme": "isin", "value": "XS0000000017"}],
        },
    },
    "boris": {
        "institution": {"name": "Broker B", "type": "broker", "country": "AM"},
        "account": {
            "kind": "brokerage",
            "label": "Boris's brokerage",
            "tracking_mode": "ledger",
            "currencies": ["EUR"],
        },
        "asset": {
            "class": "crypto",
            "name": "Token T",
            "identifiers": [
                {"scheme": "contract", "value": "0xabc123", "network": "ethereum"}
            ],
        },
    },
}


def created(client: TestClient, path: str, body: dict[str, Any], headers: Any) -> Any:
    response = client.post(path, json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def listed(client: TestClient, path: str, headers: dict[str, str]) -> Any:
    response = client.get(path, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def catalog_for(client: TestClient, name: str, headers: dict[str, str]) -> str:
    """Fill the owner's catalog, then upload with hints. Returns the import's ID."""
    catalog = CATALOGS[name]
    institution = created(client, INSTITUTIONS, catalog["institution"], headers)
    account = created(
        client,
        ACCOUNTS,
        {**catalog["account"], "institution_id": institution["id"]},
        headers,
    )
    created(client, ASSETS, catalog["asset"], headers)
    response = client.post(
        IMPORTS,
        files={"file": ("statement.csv", STATEMENT)},
        data={"account_id": account["id"], "language": "en"},
        headers=headers,
    )
    assert response.status_code == 202, response.text
    import_id: str = response.json()["import_id"]
    return import_id


def expected_context(client: TestClient, headers: dict[str, str]) -> dict[str, Any]:
    """The owner's catalog as the public API shows it, in the contract's shape."""
    return {
        "institutions": [
            {
                "institution_id": institution["id"],
                "name": institution["name"],
                "type": institution["type"],
                "country": institution["country"],
            }
            for institution in listed(client, INSTITUTIONS, headers)
        ],
        "accounts": [
            {
                "account_id": account["id"],
                "label": account["label"],
                "kind": account["kind"],
                "institution_id": account["institution_id"],
                "currencies": account["currencies"],
                "closed_on": account["closed_on"],
            }
            for account in listed(client, ACCOUNTS, headers)
        ],
        "assets": [
            {
                "asset_id": asset["id"],
                "asset_class": asset["class"],
                "name": asset["name"],
                "identifiers": [
                    {
                        "scheme": identifier["scheme"],
                        "value": identifier["value"],
                        "exchange": identifier.get("exchange"),
                        "network": identifier.get("network"),
                    }
                    for identifier in asset["identifiers"]
                ],
            }
            for asset in listed(client, ASSETS, headers)
        ],
    }


def every_value(catalog: dict[str, Any]) -> set[str]:
    """Each ID and name in a catalog, to look for in another's context."""
    return {
        str(value)
        for records in catalog.values()
        for record in records
        for key, value in record.items()
        if key.endswith("_id") or key in {"name", "label"}
        if value is not None
    }


@pytest.fixture
def owners(identity_provider: IdentityProvider) -> dict[str, dict[str, str]]:
    """New owners, whose catalogs hold only what the test makes."""
    return {name: identity_provider.bearer() for name in CATALOGS}


@pytest.fixture
def extractor(
    client: TestClient, identity_provider: IdentityProvider
) -> ControlledExtractor:
    return ControlledExtractor(client, identity_provider.service_token())


@pytest.mark.parametrize(("owner", "other"), [("boris", "alice"), ("alice", "boris")])
def test_a_jobs_context_holds_its_owners_catalog_and_nothing_of_anothers(
    client: TestClient,
    owners: dict[str, dict[str, str]],
    extractor: ControlledExtractor,
    owner: str,
    other: str,
) -> None:
    """Both owners' imports are queued. The claim takes the owner's: the other's
    import comes later."""
    imports = {name: catalog_for(client, name, owners[name]) for name in (owner, other)}
    extractor.claim()
    assert extractor.claimed is not None
    assert extractor.claimed["job_id"] == imports[owner]

    response = extractor.context()

    assert response.status_code == 200
    assert response_violations(*CONTEXT, response) == []
    context = response.json()
    own = expected_context(client, owners[owner])
    assert context["catalog"] == own
    assert context["hints"] == {
        "account_id": own["accounts"][0]["account_id"],
        "language": "en",
    }
    foreign = every_value(expected_context(client, owners[other]))
    assert [value in response.text for value in sorted(foreign)] == [False] * len(
        foreign
    )


@contextmanager
def after_the_first_institutions_query(
    engine: AsyncEngine, action: Callable[[], Awaitable[object]]
) -> Generator[None]:
    """Run ``action`` in its own transaction right after the context's first read of
    institutions. ``await_`` holds the context's transaction meanwhile."""
    ran = False

    def run_once(
        _connection: Connection,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        nonlocal ran
        if not ran and "FROM portled.institutions" in statement:
            ran = True
            await_(action())

    event.listen(engine.sync_engine, "after_cursor_execute", run_once)
    try:
        yield
    finally:
        event.remove(engine.sync_engine, "after_cursor_execute", run_once)


async def test_the_context_reads_the_catalog_from_one_snapshot(
    api_engine: AsyncEngine,
    api_uow: UnitOfWork,
    original_store: OriginalStore,
    make_user: MakeUser,
    upload_directly: UploadDirectly,
    clock: FixedClock,
) -> None:
    """An institution and its account made between the context's reads are in it
    together, or not at all: no account names an institution it lacks."""
    owner = await make_user("alice")
    import_id = await upload_directly(owner, STATEMENT)
    queue = JobQueue(
        api_uow,
        original_store,
        clock,
        LeaseTerms(lease=timedelta(seconds=120), presign_limit=timedelta(seconds=300)),
        RetryPolicy(max_technical_failures=5, base_seconds=30, max_seconds=3600),
    )
    claimed = await jobs.claim(
        queue,
        ServiceCaller(client_id="portled-doc-extractor"),
        ClaimRequest.model_validate(
            {
                "job_types": ["document_extraction"],
                "extractor": extractor_info("controlled-1", "local"),
            }
        ),
    )
    assert claimed is not None

    async def open_an_account_at_a_new_bank() -> None:
        bank = await catalog_service.create_institution(
            api_uow,
            owner,
            NewInstitution(name="Bank A", type="bank", country="GE"),
        )
        await catalog_service.create_account(
            api_uow,
            owner,
            NewAccount.model_validate(
                {
                    "kind": "bank",
                    "label": "Current account",
                    "tracking_mode": "ledger",
                    "institution_id": str(bank.id),
                }
            ),
            date(2026, 12, 1),
        )

    with after_the_first_institutions_query(api_engine, open_an_account_at_a_new_bank):
        context = await jobs.job_context(queue, claimed.lease.token, import_id)

    assert (context.catalog.institutions, context.catalog.accounts) == ([], [])

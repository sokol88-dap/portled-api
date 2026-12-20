"""Resuming an attempt: a claim after a stop returns the checkpoint, and the
extraction goes on from the next chunk to the same draft as an uninterrupted run.
An extractor with other versions starts a new attempt instead
(docs/import-pipeline.md#extraction-results-and-checkpoints)."""

from datetime import timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from src.common.clock import FixedClock
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from src.imports.tables import (
    document_fragments,
    draft_items,
    evidence_refs,
    import_attempts,
)
from support.contract import response_violations
from support.controlled_extractor import (
    CSV_BANK_A,
    ControlledExtractor,
    recorded,
    statement,
)

if TYPE_CHECKING:
    from conftest import IdentityProvider

pytestmark = pytest.mark.usefixtures("empty_queue")

IMPORTS = "/api/v1/imports"
ME = "/api/v1/auth/me"
PAST_THE_LEASE = timedelta(seconds=121)

type Json = dict[str, Any]


def uploaded(client: TestClient, headers: dict[str, str]) -> str:
    response = client.post(
        IMPORTS,
        files={"file": ("statement.csv", statement(CSV_BANK_A))},
        headers=headers,
    )
    assert response.status_code == 202, response.text
    import_id: str = response.json()["import_id"]
    return import_id


def owner_of(client: TestClient, headers: dict[str, str]) -> OwnerId:
    return OwnerId(UUID(client.get(ME, headers=headers).json()["id"]))


async def evidence_of(
    uow: UnitOfWork, owner: OwnerId, job_id: str
) -> list[tuple[int, str, str, list[str], str]]:
    """The job's draft as it reads, without its IDs."""
    async with uow.owner_transaction(owner) as session:
        found = await session.execute(
            select(
                draft_items.c.seq,
                draft_items.c.kind,
                document_fragments.c.ref,
                evidence_refs.c.fields,
                evidence_refs.c.excerpt,
            )
            .join(draft_items, draft_items.c.id == evidence_refs.c.draft_item_id)
            .join(
                document_fragments,
                document_fragments.c.id == evidence_refs.c.fragment_id,
            )
            .where(evidence_refs.c.job_id == UUID(job_id))
            .order_by(draft_items.c.seq, document_fragments.c.ref)
        )
        return [(row.seq, row.kind, row.ref, row.fields, row.excerpt) for row in found]


async def attempts_of(
    uow: UnitOfWork, owner: OwnerId, job_id: str
) -> list[tuple[int, str]]:
    async with uow.owner_transaction(owner) as session:
        found = await session.execute(
            select(import_attempts.c.attempt_no, import_attempts.c.status)
            .where(import_attempts.c.job_id == UUID(job_id))
            .order_by(import_attempts.c.attempt_no)
        )
        return [(row.attempt_no, row.status) for row in found]


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def first(
    client: TestClient, identity_provider: IdentityProvider
) -> ControlledExtractor:
    return ControlledExtractor(client, identity_provider.service_token())


@pytest.fixture
def second(
    client: TestClient, identity_provider: IdentityProvider
) -> ControlledExtractor:
    return ControlledExtractor(
        client, identity_provider.service_token(), instance_id="controlled-2"
    )


async def test_a_takeover_resumes_from_the_last_saved_chunk(
    client: TestClient,
    alice: dict[str, str],
    identity_provider: IdentityProvider,
    first: ControlledExtractor,
    second: ControlledExtractor,
    clock: FixedClock,
    api_uow: UnitOfWork,
) -> None:
    import_id = uploaded(client, alice)
    first.claim()
    saved = first.put_chunk(1)
    clock.advance(PAST_THE_LEASE)

    taken_over = second.claim()

    assert taken_over.status_code == 200
    assert response_violations("/jobs/claim", "post", taken_over) == []
    claimed = taken_over.json()
    assert claimed["attempt"] == {
        "attempt_id": first.attempt_id(),
        "attempt_no": 1,
        "resumed": True,
    }
    assert claimed["checkpoint"] == {
        "next_chunk_no": 2,
        "completed_chunks": [
            {"chunk_no": 1, "digest": saved.json()["digest"], "locator": "rows:1-7"}
        ],
        "carry_in": recorded(CSV_BANK_A, "chunk-1")["carry_out"],
    }
    stale = first.put_chunk(2)
    assert (stale.status_code, stale.json()["error"]["lease_status"]) == (
        409,
        "superseded",
    )
    assert second.run().status_code == 200

    uninterrupted_import = uploaded(client, identity_provider.bearer("boris"))
    uninterrupted = ControlledExtractor(
        client, identity_provider.service_token(), instance_id="controlled-3"
    )
    assert uninterrupted.run().status_code == 200
    boris = owner_of(client, identity_provider.bearer("boris"))
    assert await evidence_of(
        api_uow, owner_of(client, alice), import_id
    ) == await evidence_of(api_uow, boris, uninterrupted_import)
    assert await attempts_of(api_uow, owner_of(client, alice), import_id) == [
        (1, "completed")
    ]


async def test_a_released_job_resumes_with_the_same_versions(
    client: TestClient,
    alice: dict[str, str],
    first: ControlledExtractor,
    second: ControlledExtractor,
) -> None:
    uploaded(client, alice)
    first.claim()
    first.put_chunk(1)
    first.release()

    claimed = second.claim().json()

    assert (claimed["attempt"]["resumed"], claimed["checkpoint"]["next_chunk_no"]) == (
        True,
        2,
    )


async def test_an_extractor_with_other_versions_starts_a_new_attempt(
    client: TestClient,
    alice: dict[str, str],
    identity_provider: IdentityProvider,
    first: ControlledExtractor,
    api_uow: UnitOfWork,
) -> None:
    import_id = uploaded(client, alice)
    first.claim()
    first.put_chunk(1)
    first.release()
    upgraded = ControlledExtractor(
        client,
        identity_provider.service_token(),
        instance_id="controlled-2",
        model_identifier="controlled-v2",
    )

    claimed = upgraded.claim().json()

    assert (claimed["attempt"]["attempt_no"], claimed["attempt"]["resumed"]) == (
        2,
        False,
    )
    assert claimed["checkpoint"] == {
        "next_chunk_no": 1,
        "completed_chunks": [],
        "carry_in": None,
    }
    assert await attempts_of(api_uow, owner_of(client, alice), import_id) == [
        (1, "superseded"),
        (2, "open"),
    ]
    assert upgraded.run().json()["item_count"] == 7

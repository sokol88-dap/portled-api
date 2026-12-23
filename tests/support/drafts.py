"""Importing a recorded statement, reading its draft items, and writing by hand
what the import commit of step 3.9 will write for them."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from fastapi.testclient import TestClient
from sqlalchemy import insert, select

from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork
from src.imports.tables import (
    draft_items,
    evidence_links,
    evidence_refs,
    import_account_refs,
)
from src.ledger.tables import operation_sources
from support.controlled_extractor import ControlledExtractor, recorded, statement

IMPORTS = "/api/v1/imports"

type Json = dict[str, Any]


def upload_statement(client: TestClient, headers: dict[str, str], name: str) -> str:
    response = client.post(
        IMPORTS,
        files={"file": ("statement.csv", statement(name))},
        headers=headers,
    )
    assert response.status_code == 202, response.text
    import_id: str = response.json()["import_id"]
    return import_id


def extract(
    client: TestClient,
    extractor: ControlledExtractor,
    headers: dict[str, str],
    fixture: str,
    suggested: Mapping[str, str],
) -> str:
    """Upload the statement of ``fixture`` and extract it, with ``suggested``, an
    account ID by account ref, as the extractor's suggestions."""
    import_id = upload_statement(client, headers, fixture)
    extractor.fixture = fixture
    claimed = extractor.claim()
    assert claimed.status_code == 200, claimed.text
    assert extractor.job_id() == import_id
    extractor.download()
    chunk = recorded(fixture, "chunk-1")
    for account in chunk["accounts"]:
        account["suggested_account_id"] = suggested.get(account["ref"])
    saved = extractor.put_chunk(1, chunk)
    assert saved.status_code == 201, saved.text
    completed = extractor.complete()
    assert completed.status_code == 200, completed.text
    return import_id


@dataclass(frozen=True, slots=True)
class Draft:
    """A draft item's matching. An item it names is written as its ``seq``."""

    candidates: list[Json]
    proposal: Json | None

    def targets(self) -> set[str]:
        """Every record the item is offered or proposed to link."""
        named = [*self.candidates, self.proposal or {}]
        return {found["target_id"] for found in named if "target_id" in found}


async def drafts(uow: UnitOfWork, owner: OwnerId, import_id: str) -> dict[int, Draft]:
    async with uow.owner_transaction(owner) as session:
        found = (
            await session.execute(
                select(
                    draft_items.c.id,
                    draft_items.c.seq,
                    draft_items.c.candidates,
                    draft_items.c.proposed_decision,
                )
                .where(draft_items.c.job_id == UUID(import_id))
                .order_by(draft_items.c.seq)
            )
        ).all()
    seqs = {str(row.id): row.seq for row in found}

    def named(stored: Json) -> Json:
        return {
            name: seqs[value] if name in ("item_id", "with_item_id") else value
            for name, value in stored.items()
        }

    return {
        row.seq: Draft(
            [named(candidate) for candidate in row.candidates],
            None if row.proposed_decision is None else named(row.proposed_decision),
        )
        for row in found
    }


async def commit_by_hand(
    uow: UnitOfWork,
    owner: OwnerId,
    import_id: str,
    records: Mapping[int, str],
    kind: str = "operation",
) -> None:
    """Link each item of ``records``, by its ``seq``, to the record of ``kind`` made
    for it: an evidence link for each piece of its evidence, and, for an operation,
    its external ID at its account."""
    async with uow.owner_transaction(owner) as session:
        evidence = await session.execute(
            select(draft_items.c.seq, evidence_refs.c.id)
            .join_from(
                evidence_refs,
                draft_items,
                draft_items.c.id == evidence_refs.c.draft_item_id,
            )
            .where(
                draft_items.c.job_id == UUID(import_id),
                draft_items.c.seq.in_(records),
            )
        )
        await session.execute(
            insert(evidence_links),
            [
                {
                    "owner_id": owner,
                    "id": new_id(),
                    "evidence_ref_id": row.id,
                    "target_kind": kind,
                    f"{kind}_id": UUID(records[row.seq]),
                }
                for row in evidence
            ],
        )
        sources = await session.execute(
            select(
                draft_items.c.seq,
                draft_items.c.fields["external_id"].astext.label("external_id"),
                import_account_refs.c.mapped_account_id,
            )
            .join_from(
                draft_items,
                import_account_refs,
                (import_account_refs.c.attempt_id == draft_items.c.attempt_id)
                & (import_account_refs.c.ref == draft_items.c.account_ref),
            )
            .where(
                draft_items.c.job_id == UUID(import_id),
                draft_items.c.seq.in_(records),
            )
        )
        external = [row for row in sources if kind == "operation" and row.external_id]
    for row in external:
        await record_source(
            uow,
            owner,
            records[row.seq],
            str(row.mapped_account_id),
            row.external_id,
        )


async def record_source(
    uow: UnitOfWork, owner: OwnerId, operation: str, account: str, external_id: str
) -> None:
    """The external ID a statement gives ``operation`` at ``account``."""
    async with uow.owner_transaction(owner) as session:
        await session.execute(
            insert(operation_sources).values(
                owner_id=owner,
                id=new_id(),
                operation_id=UUID(operation),
                account_id=UUID(account),
                source_system="statement",
                external_id=external_id,
            )
        )

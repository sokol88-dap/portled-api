"""Importing a recorded statement, reviewing its draft items, and committing it: over
HTTP, or by hand, for a test that needs only the links a commit writes."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx2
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
from support.controlled_extractor import ControlledExtractor, recorded, statement_file

IMPORTS = "/api/v1/imports"
# The fields the one citation of an item that ``import_items`` extracts supports.
CITED = [
    "kind",
    "type",
    "booked_on",
    "document_date",
    "amount",
    "currency",
    "direction",
    "components",
    "terms",
]

type Json = dict[str, Any]


def upload_statement(client: httpx2.Client, headers: dict[str, str], name: str) -> str:
    file = statement_file(name)
    response = client.post(
        IMPORTS,
        files={"file": (file.name, file.read_bytes())},
        headers=headers,
    )
    assert response.status_code == 202, response.text
    import_id: str = response.json()["import_id"]
    return import_id


def extract(
    client: httpx2.Client,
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


def import_items(
    client: httpx2.Client,
    extractor: ControlledExtractor,
    headers: dict[str, str],
    accounts: Mapping[str, str],
    items: Sequence[Json],
    content: bytes | None = None,
) -> str:
    """Upload a statement and extract ``items`` from it, each cited by a row of its
    own, with ``accounts``, an account ID by its ref, as the suggestions."""
    uploaded = client.post(
        IMPORTS,
        files={"file": ("statement.csv", content or str(new_id()).encode())},
        headers=headers,
    )
    assert uploaded.status_code == 202, uploaded.text
    assert extractor.claim().status_code == 200
    body = recorded("a08_statement", "chunk-1")
    refs = [f"r{number}" for number in range(1, len(items) + 1)]
    body["fragments"] = [
        {
            "ref": ref,
            "kind": "rows",
            "locator": f"rows:{number}",
            "row_start": number,
            "row_end": number,
            "text": f"row {number}",
            "ocr": False,
        }
        for number, ref in enumerate(refs, start=1)
    ]
    body["sections"] = []
    body["accounts"] = [
        {"ref": ref, "suggested_account_id": account}
        for ref, account in accounts.items()
    ]
    body["items"] = [
        {
            "evidence": [
                {"fields": CITED, "fragment_refs": [ref], "excerpt": f"row {number}"}
            ],
            **stated,
            "item_no": number,
        }
        for number, (stated, ref) in enumerate(zip(items, refs, strict=True), start=1)
    ]
    saved = extractor.put_chunk(1, body)
    assert saved.status_code == 201, saved.text
    completed = extractor.complete(recorded("a08_statement", "complete"))
    assert completed.status_code == 200, completed.text
    return extractor.job_id()


def items_of(
    client: httpx2.Client, headers: dict[str, str], import_id: str
) -> list[Json]:
    """The draft items of the import, in the document's order."""
    response = client.get(f"{IMPORTS}/{import_id}/items", headers=headers)
    assert response.status_code == 200, response.text
    items: list[Json] = response.json()["items"]
    return items


def review(
    client: httpx2.Client,
    headers: dict[str, str],
    import_id: str,
    item: Json,
    **change: object,
) -> Json:
    """The item after a change of the review that must be accepted."""
    response = client.patch(
        f"{IMPORTS}/{import_id}/items/{item['id']}", json=change, headers=headers
    )
    assert response.status_code == 200, response.text
    changed: Json = response.json()["item"]
    return changed


def send_commit(
    client: httpx2.Client,
    headers: dict[str, str],
    import_id: str,
    key: str | None = None,
) -> httpx2.Response:
    """Commit the import at its current revision."""
    found = client.get(f"{IMPORTS}/{import_id}", headers=headers)
    assert found.status_code == 200, found.text
    keyed = {} if key is None else {"Idempotency-Key": key}
    return client.post(
        f"{IMPORTS}/{import_id}/commit",
        json={"expected_revision": found.json()["revision"]},
        headers={**headers, **keyed},
    )


def committed(client: httpx2.Client, headers: dict[str, str], import_id: str) -> Json:
    """The result of a commit that must succeed."""
    response = send_commit(client, headers, import_id)
    assert response.status_code == 200, response.text
    result: Json = response.json()
    return result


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

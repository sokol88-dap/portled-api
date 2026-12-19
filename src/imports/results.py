"""Queries on an attempt's extraction results, in the caller's owner transaction
(docs/import-pipeline.md#extraction-results-and-checkpoints)."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final
from uuid import UUID

from sqlalchemy import BindParameter, Text, any_, func, literal, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from src.catalog import repository as catalog
from src.common.ids import OwnerId, new_id
from src.imports.core.results import (
    ChunkDraft,
    ChunkResult,
    DraftAccount,
    MergedItem,
)
from src.imports.tables import (
    document_fragments,
    draft_items,
    evidence_refs,
    import_account_refs,
    import_chunks,
)

# The item fields draft_items keeps apart from ``fields``: in columns of their own,
# as evidence rows, or, for the extractor's issues, in the chunk until step 3.6.
_KEPT_APART: Final[set[str]] = {
    "item_no",
    "section_ref",
    "kind",
    "type",
    "account_ref",
    "evidence",
    "extractor_issues",
}
# An account ref's columns, and the suggestion checked into mapped_account_id.
_ACCOUNT_COLUMNS: Final[set[str]] = {"ref", "label", "suggested_account_id"}


@dataclass(frozen=True, slots=True)
class SavedChunk:
    """A chunk of the checkpoint, with what it hands on to the next one."""

    chunk_no: int
    digest: bytes
    locator: str
    carry_out: dict[str, Any]


@dataclass(frozen=True, slots=True)
class DraftOf:
    """Where a merged draft belongs."""

    owner: OwnerId
    file_id: UUID
    job_id: UUID
    attempt_id: UUID


async def saved_chunks(session: AsyncSession, attempt_id: UUID) -> list[SavedChunk]:
    """The attempt's chunks in order: its checkpoint."""
    found = await session.execute(
        select(
            import_chunks.c.chunk_no,
            import_chunks.c.digest,
            import_chunks.c.locator,
            import_chunks.c.result["carry_out"].label("carry_out"),
        )
        .where(import_chunks.c.attempt_id == attempt_id)
        .order_by(import_chunks.c.chunk_no)
    )
    return [
        SavedChunk(row.chunk_no, row.digest, row.locator, row.carry_out)
        for row in found
    ]


async def saved_count(session: AsyncSession, attempt_id: UUID) -> int:
    """How many chunks the attempt saved: they are numbered from 1, without gaps."""
    found: int = (
        await session.execute(
            select(func.count()).where(import_chunks.c.attempt_id == attempt_id)
        )
    ).scalar_one()
    return found


async def chunk_digest(session: AsyncSession, attempt_id: UUID, chunk_no: int) -> bytes:
    """The digest of a saved chunk."""
    digest: bytes = (
        await session.execute(
            select(import_chunks.c.digest).where(
                import_chunks.c.attempt_id == attempt_id,
                import_chunks.c.chunk_no == chunk_no,
            )
        )
    ).scalar_one()
    return digest


async def known_refs(
    session: AsyncSession, attempt_id: UUID, refs: Collection[str]
) -> set[str]:
    """Those of ``refs`` that name a saved fragment of the attempt."""
    return set(
        await session.scalars(
            select(document_fragments.c.ref).where(
                document_fragments.c.attempt_id == attempt_id,
                document_fragments.c.ref == any_(_texts(refs)),
            )
        )
    )


async def insert_chunk(
    session: AsyncSession,
    owner: OwnerId,
    lease_id: UUID,
    chunk: ChunkResult,
    sent: Mapping[str, object],
    digest: bytes,
    saved_at: datetime,
) -> None:
    """The chunk as it was sent, which its digest is of, and its fragments."""
    await session.execute(
        import_chunks.insert().values(
            owner_id=owner,
            id=new_id(),
            attempt_id=chunk.attempt_id,
            chunk_no=chunk.chunk_no,
            digest=digest,
            locator=chunk.locator,
            result=sent,
            lease_id=lease_id,
            saved_at=saved_at,
        )
    )
    if chunk.fragments:
        await session.execute(
            document_fragments.insert(),
            [
                {
                    **fragment.model_dump(mode="json"),
                    "owner_id": owner,
                    "id": new_id(),
                    "attempt_id": chunk.attempt_id,
                    "chunk_no": chunk.chunk_no,
                }
                for fragment in chunk.fragments
            ],
        )


async def chunk_draft(
    session: AsyncSession, attempt_id: UUID, chunk_no: int
) -> ChunkDraft:
    """What a saved chunk adds to the draft, read without its fragments, which are
    stored apart."""
    found = (
        await session.execute(
            select(
                import_chunks.c.result["sections"].label("sections"),
                import_chunks.c.result["accounts"].label("accounts"),
                import_chunks.c.result["items"].label("items"),
            ).where(
                import_chunks.c.attempt_id == attempt_id,
                import_chunks.c.chunk_no == chunk_no,
            )
        )
    ).one()
    return ChunkDraft(
        chunk_no=chunk_no,
        sections=found.sections,
        accounts=found.accounts,
        items=found.items,
    )


async def insert_account_refs(
    session: AsyncSession, draft_of: DraftOf, accounts: Sequence[DraftAccount]
) -> None:
    """A suggested account the owner's row policies don't show is dropped."""
    if not accounts:
        return
    suggested = {
        account.suggested_account_id
        for account in accounts
        if account.suggested_account_id is not None
    }
    owned = await catalog.find_accounts(session, suggested) if suggested else {}
    await session.execute(
        import_account_refs.insert(),
        [
            {
                **_belonging(draft_of),
                "id": new_id(),
                "ref": account.ref,
                "label": account.label,
                "inferred": account.model_dump(mode="json", exclude=_ACCOUNT_COLUMNS),
                "mapped_account_id": (
                    account.suggested_account_id
                    if account.suggested_account_id in owned
                    else None
                ),
            }
            for account in accounts
        ],
    )


async def insert_items(
    session: AsyncSession, draft_of: DraftOf, items: Sequence[MergedItem]
) -> None:
    """The draft items of one chunk, and their evidence. A fragment the item cited
    with other excerpts is supported by its whole text."""
    if not items:
        return
    item_ids = [new_id() for _ in items]
    await session.execute(
        draft_items.insert(),
        [
            {
                **_belonging(draft_of),
                "id": item_id,
                "seq": entry.seq,
                "chunk_no": entry.chunk_no,
                "section_ref": entry.item.section_ref,
                "kind": entry.item.kind,
                "type": entry.item.type,
                "account_ref": entry.item.account_ref,
                "fields": entry.item.model_dump(mode="json", exclude=_KEPT_APART),
            }
            for item_id, entry in zip(item_ids, items, strict=True)
        ],
    )
    cited = {evidence.fragment_ref for entry in items for evidence in entry.evidence}
    fragments = await _fragments(session, draft_of.attempt_id, cited)
    await session.execute(
        evidence_refs.insert(),
        [
            {
                **_belonging(draft_of),
                "id": new_id(),
                "file_id": draft_of.file_id,
                "draft_item_id": item_id,
                "fragment_id": fragments[evidence.fragment_ref].id,
                "fields": list(evidence.fields),
                "excerpt": (
                    fragments[evidence.fragment_ref].text
                    if evidence.excerpt is None
                    else evidence.excerpt
                ),
            }
            for item_id, entry in zip(item_ids, items, strict=True)
            for evidence in entry.evidence
        ],
    )


def _belonging(draft_of: DraftOf) -> dict[str, object]:
    return {
        "owner_id": draft_of.owner,
        "job_id": draft_of.job_id,
        "attempt_id": draft_of.attempt_id,
    }


@dataclass(frozen=True, slots=True)
class _Fragment:
    id: UUID
    text: str


async def _fragments(
    session: AsyncSession, attempt_id: UUID, refs: Collection[str]
) -> dict[str, _Fragment]:
    """The ID and text of each of the attempt's fragments named in ``refs``."""
    found = await session.execute(
        select(
            document_fragments.c.ref, document_fragments.c.id, document_fragments.c.text
        ).where(
            document_fragments.c.attempt_id == attempt_id,
            document_fragments.c.ref == any_(_texts(refs)),
        )
    )
    return {row.ref: _Fragment(row.id, row.text) for row in found}


def _texts(values: Collection[str]) -> BindParameter[Sequence[str]]:
    """One array parameter: an IN list takes one per value, of at most 65,535."""
    return literal(list(values), ARRAY(Text))

"""Queries on an attempt's extraction results, in the caller's owner transaction,
and the draft they make, with the issues of its checks
(docs/import-pipeline.md#extraction-results-and-checkpoints,
docs/import-pipeline.md#validation-checks)."""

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
from src.imports.core.checks import (
    Cited,
    DraftContext,
    ItemIssue,
    check_item,
    counted,
)
from src.imports.core.reconciliation import Reconciliation
from src.imports.core.results import (
    CarryContext,
    ChunkDraft,
    ChunkResult,
    DraftAccount,
    DraftMerge,
    DraftSection,
    Fragment,
    MergedItem,
    numbered,
)
from src.imports.tables import (
    document_fragments,
    draft_items,
    evidence_refs,
    import_account_refs,
    import_chunks,
)

# The item fields draft_items keeps apart from ``fields``: in columns of their own,
# as evidence rows, or, for the extractor's issues, in ``issues``.
_KEPT_APART: Final[set[str]] = {
    "item_no",
    "section_ref",
    "kind",
    "type",
    "account_ref",
    "evidence",
    "extractor_issues",
}
# The columns of a fragment that are the contract's Fragment.
_FRAGMENT_COLUMNS: Final = tuple(Fragment.model_fields)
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


@dataclass(frozen=True, slots=True)
class SavedDraft:
    """What the completion records of a saved draft."""

    item_count: int
    sections: tuple[DraftSection, ...]


async def save_draft(
    session: AsyncSession, draft_of: DraftOf, chunk_count: int, *, spreadsheet: bool
) -> SavedDraft:
    """Merge the attempt's chunks into draft items, with their evidence and the
    issues of their checks, and its account refs.

    The chunks are read one at a time, three times, so a large attempt is never all
    in memory: for the merged sections and accounts, which every item's checks
    need; then with the fragments their items cite, for each section's
    reconciliation, which counts an item only as far as its checks support it;
    and last for the items, written with their issues. A fragment is read with
    the conventions of the chunk that sent it, kept from the first pass, even
    when a later chunk's item cites it.
    """
    merging = DraftMerge()
    carries: dict[int, CarryContext] = {}
    for chunk_no in range(1, chunk_count + 1):
        chunk = await _chunk_draft(session, draft_of.attempt_id, chunk_no)
        carries[chunk_no] = chunk.carry_out
        merging.add(chunk)
    mapped = await _insert_account_refs(session, draft_of, merging.accounts)
    context = DraftContext(
        sections={section.ref: section for section in merging.sections},
        accounts={account.ref: account for account in merging.accounts},
        mapped_refs=mapped,
        spreadsheet=spreadsheet,
    )
    reconciliation = Reconciliation(context.sections)
    item_count = 0
    for chunk_no in range(1, chunk_count + 1):
        chunk = await _chunk_draft(session, draft_of.attempt_id, chunk_no)
        items = numbered(chunk, item_count)
        fragments = await _fragments(session, draft_of.attempt_id, _cited(items))
        cited = _as_cited(fragments, carries)
        for entry in items:
            reconciliation.add(entry, counted(entry.item, cited, context))
        item_count += len(items)
    reconciled = reconciliation.issues()
    item_count = 0
    for chunk_no in range(1, chunk_count + 1):
        chunk = await _chunk_draft(session, draft_of.attempt_id, chunk_no)
        items = numbered(chunk, item_count)
        await _insert_checked_items(
            session, draft_of, _Checking(carries, context, reconciled), items
        )
        item_count += len(items)
    return SavedDraft(item_count, merging.sections)


@dataclass(frozen=True, slots=True)
class _Checking:
    """What the checks of a chunk's items read beside their fragments: each chunk's
    conventions, the attempt's draft, and its reconciliation's issues by ``seq``."""

    carries: Mapping[int, CarryContext]
    draft: DraftContext
    reconciled: Mapping[int, list[ItemIssue]]


async def _insert_checked_items(
    session: AsyncSession,
    draft_of: DraftOf,
    checking: _Checking,
    items: Sequence[MergedItem],
) -> None:
    fragments = await _fragments(session, draft_of.attempt_id, _cited(items))
    cited = _as_cited(fragments, checking.carries)
    issues = [
        [
            *check_item(entry.item, cited, checking.draft),
            *checking.reconciled.get(entry.seq, []),
        ]
        for entry in items
    ]
    await _insert_items(session, draft_of, items, fragments, issues)


def _as_cited(
    fragments: Mapping[str, _StoredFragment], carries: Mapping[int, CarryContext]
) -> dict[str, Cited]:
    return {
        ref: Cited(stored.fragment, carries[stored.chunk_no])
        for ref, stored in fragments.items()
    }


def _cited(items: Sequence[MergedItem]) -> set[str]:
    return {evidence.fragment_ref for entry in items for evidence in entry.evidence}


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


async def _chunk_draft(
    session: AsyncSession, attempt_id: UUID, chunk_no: int
) -> ChunkDraft:
    """What a saved chunk adds to the draft, read without its fragments, which are
    stored apart."""
    found = (
        await session.execute(
            select(
                import_chunks.c.result["carry_out"].label("carry_out"),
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
        carry_out=found.carry_out,
        sections=found.sections,
        accounts=found.accounts,
        items=found.items,
    )


async def _insert_account_refs(
    session: AsyncSession, draft_of: DraftOf, accounts: Sequence[DraftAccount]
) -> frozenset[str]:
    """The refs mapped to one of the owner's accounts. A suggested account the
    owner's row policies don't show is dropped."""
    if not accounts:
        return frozenset()
    suggested = {
        account.suggested_account_id
        for account in accounts
        if account.suggested_account_id is not None
    }
    owned = await catalog.find_accounts(session, suggested) if suggested else {}
    mapped = frozenset(
        account.ref for account in accounts if account.suggested_account_id in owned
    )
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
                    account.suggested_account_id if account.ref in mapped else None
                ),
            }
            for account in accounts
        ],
    )
    return mapped


async def _insert_items(
    session: AsyncSession,
    draft_of: DraftOf,
    items: Sequence[MergedItem],
    fragments: Mapping[str, _StoredFragment],
    issues: Sequence[Sequence[ItemIssue]],
) -> None:
    """The draft items of one chunk, each with its ``issues``, and their evidence,
    from ``fragments``. A fragment the item cited with other excerpts is supported
    by its whole text."""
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
                "issues": [
                    issue.model_dump(mode="json", exclude_none=True)
                    for issue in item_issues
                ],
            }
            for item_id, entry, item_issues in zip(item_ids, items, issues, strict=True)
        ],
    )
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
                    fragments[evidence.fragment_ref].fragment.text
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
class _StoredFragment:
    """A saved fragment of the attempt, as its chunk sent it, with its ID and the
    chunk's number."""

    id: UUID
    chunk_no: int
    fragment: Fragment


async def _fragments(
    session: AsyncSession, attempt_id: UUID, refs: Collection[str]
) -> dict[str, _StoredFragment]:
    """Each of the attempt's fragments named in ``refs``."""
    columns = [document_fragments.c[name] for name in _FRAGMENT_COLUMNS]
    found = await session.execute(
        select(document_fragments.c.id, document_fragments.c.chunk_no, *columns).where(
            document_fragments.c.attempt_id == attempt_id,
            document_fragments.c.ref == any_(_texts(refs)),
        )
    )
    return {
        row["ref"]: _StoredFragment(
            row["id"],
            row["chunk_no"],
            Fragment.model_validate({name: row[name] for name in _FRAGMENT_COLUMNS}),
        )
        for row in found.mappings()
    }


def _texts(values: Collection[str]) -> BindParameter[Sequence[str]]:
    """One array parameter: an IN list takes one per value, of at most 65,535."""
    return literal(list(values), ARRAY(Text))

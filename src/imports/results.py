"""Queries on an attempt's extraction results, in the caller's owner transaction,
and the draft they make, with the issues of its checks and its matching
(docs/import-pipeline.md#extraction-results-and-checkpoints,
docs/import-pipeline.md#validation-checks,
docs/import-pipeline.md#ledger-matching)."""

import json
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import batched
from typing import Any, Final
from uuid import UUID

import anyio.to_thread
from sqlalchemy import (
    BindParameter,
    Text,
    Uuid,
    any_,
    cast,
    column,
    func,
    literal,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from src.catalog import repository as catalog
from src.common.ids import OwnerId, new_id
from src.imports.core import matching
from src.imports.core.checks import DraftContext, ItemIssue, check_item, counted
from src.imports.core.facts import (
    Assets,
    ItemContext,
    ItemFacts,
    ReuploadKey,
    item_facts,
    reupload_key,
)
from src.imports.core.reconciliation import Reconciliation
from src.imports.core.results import (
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
    evidence_links,
    evidence_refs,
    import_account_refs,
    import_chunks,
)
from src.ledger import repository as ledger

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
# The matched items written by one statement.
_WRITE_BATCH: Final = 1000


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
    session: AsyncSession, draft_of: DraftOf, chunk_count: int
) -> SavedDraft:
    """Merge the attempt's chunks into draft items, with their evidence and the
    issues of their checks, and its account refs, and match the items.

    The chunks are read one at a time, three times, so a large attempt's chunks are
    never all in memory: for the merged sections and accounts, which every item's
    checks need; then for each section's reconciliation; and last, with the
    fragments their items cite, for the items, written with their issues. Matching
    then holds the facts of every item at once, as any two may be one transfer or
    exchange.
    """
    merging = DraftMerge()
    for chunk_no in range(1, chunk_count + 1):
        merging.add(await _chunk_draft(session, draft_of.attempt_id, chunk_no))
    mapped = await _insert_account_refs(session, draft_of, merging.accounts)
    context = DraftContext(
        sections={section.ref: section for section in merging.sections},
        accounts={account.ref: account for account in merging.accounts},
        mapped_refs=frozenset(mapped),
    )
    reconciliation = Reconciliation(context.sections)
    item_count = 0
    for chunk_no in range(1, chunk_count + 1):
        chunk = await _chunk_draft(session, draft_of.attempt_id, chunk_no)
        items = numbered(chunk, item_count)
        for entry in items:
            reconciliation.add(entry, counted(entry.item, context))
        item_count += len(items)
    reconciled = reconciliation.issues()
    item_count = 0
    facts: list[ItemFacts] = []
    for chunk_no in range(1, chunk_count + 1):
        chunk = await _chunk_draft(session, draft_of.attempt_id, chunk_no)
        items = numbered(chunk, item_count)
        facts += await _insert_checked_items(
            session, draft_of, context, mapped, reconciled, items
        )
        item_count += len(items)
    await _match(session, draft_of.file_id, facts)
    return SavedDraft(item_count, merging.sections)


async def _insert_checked_items(
    session: AsyncSession,
    draft_of: DraftOf,
    context: DraftContext,
    mapped: Mapping[str, UUID],
    reconciled: Mapping[int, list[ItemIssue]],
    items: Sequence[MergedItem],
) -> list[ItemFacts]:
    """The items with the issues of their checks, and those of their
    reconciliation, by ``seq``. Returns what matching reads of them."""
    stored = await _fragments(session, draft_of.attempt_id, _cited(items))
    fragments = {ref: found.fragment for ref, found in stored.items()}
    issues = [
        [
            *check_item(entry.item, fragments, context),
            *reconciled.get(entry.seq, []),
        ]
        for entry in items
    ]
    item_ids = await _insert_items(session, draft_of, items, stored, issues)
    reading = ItemContext(context, mapped, await _assets(session, items))
    return [
        item_facts(item_id, entry, fragments, reading)
        for item_id, entry in zip(item_ids, items, strict=True)
    ]


async def _assets(session: AsyncSession, items: Sequence[MergedItem]) -> Assets:
    """The owner's assets that the items name."""
    currencies = {e.item.currency for e in items if e.item.currency is not None}
    hints = {e.item.asset_hint for e in items if e.item.asset_hint is not None}
    return Assets(
        fiat=await catalog.fiat_asset_ids(session, currencies),
        identified=await catalog.identified_assets(session, hints),
    )


async def _match(
    session: AsyncSession, file_id: UUID, items: Sequence[ItemFacts]
) -> None:
    """Each item's candidates and proposal, from the owner's records."""
    records = await _records(session, file_id, matching.searches(items))
    # Seconds of work for a large attempt, so in a worker thread, which gets plain
    # values and never the session.
    outcomes = await anyio.to_thread.run_sync(matching.match, items, records)
    await _store_matches(session, outcomes)


async def _records(
    session: AsyncSession, file_id: UUID, wanted: matching.Searches
) -> matching.Records:
    """The owner's records that could concern the items, read in the owner's
    context, so never another owner's."""
    committed = await _committed(session, file_id)
    targets: defaultdict[matching.TargetKind, set[UUID]] = defaultdict(set)
    for record in committed:
        targets[record.target.kind].add(record.target.id)
    named = targets[matching.TargetKind.OPERATION]
    named |= await ledger.operations_with_external_ids(
        session, matching.SOURCE_SYSTEM, wanted.external_ids
    )
    legs = [
        *await ledger.legs_of_quantities(session, wanted.moved),
        *await ledger.legs_of_operations(session, named),
    ]
    return matching.Records(
        legs=legs,
        sources=await ledger.external_ids_of(
            session, matching.SOURCE_SYSTEM, {leg.operation_id for leg in legs}
        ),
        pending=await ledger.pending_transfers(session, wanted.receipts),
        snapshots=await ledger.active_snapshots(
            session, wanted.stood, targets[matching.TargetKind.BALANCE_SNAPSHOT]
        ),
        terms_accounts=await catalog.terms_accounts(
            session, targets[matching.TargetKind.DEPOSIT_TERMS]
        ),
        committed=committed,
    )


async def _committed(session: AsyncSession, file_id: UUID) -> list[matching.Committed]:
    """What earlier imports of the stored file committed, one for each item and
    record its evidence is linked to."""
    target_id = func.coalesce(
        evidence_links.c.operation_id,
        evidence_links.c.balance_snapshot_id,
        evidence_links.c.deposit_terms_id,
    )
    query = (
        select(
            draft_items.c.id,
            draft_items.c.kind,
            draft_items.c.type,
            draft_items.c.fields,
            evidence_links.c.target_kind,
            target_id.label("target_id"),
            document_fragments.c.locator,
        )
        .join_from(
            evidence_links,
            evidence_refs,
            evidence_refs.c.id == evidence_links.c.evidence_ref_id,
        )
        .join(draft_items, draft_items.c.id == evidence_refs.c.draft_item_id)
        .join(
            document_fragments, document_fragments.c.id == evidence_refs.c.fragment_id
        )
        .where(evidence_refs.c.file_id == file_id)
    )
    keys: dict[tuple[UUID, matching.Target], ReuploadKey] = {}
    locators: defaultdict[tuple[UUID, matching.Target], set[str]] = defaultdict(set)
    # Read as a stream: a file may have committed as many records as it has items.
    async for row in await session.stream(query):
        target = matching.Target(matching.TargetKind(row.target_kind), row.target_id)
        linked = (row.id, target)
        if linked not in keys:
            keys[linked] = reupload_key(row.kind, row.type, row.fields)
        locators[linked].add(row.locator)
    return [
        matching.Committed(key, target, frozenset(locators[item_id, target]))
        for (item_id, target), key in keys.items()
    ]


async def _store_matches(
    session: AsyncSession, outcomes: Sequence[matching.Outcome]
) -> None:
    """The candidates and proposals of the items that have any."""
    matched = [found for found in outcomes if found.candidates or found.proposal]
    # The last batch is the rest, so it may be shorter.
    for batch in batched(matched, _WRITE_BATCH, strict=False):
        sent = (
            func.unnest(
                literal([found.item_id for found in batch], ARRAY(Uuid)),
                literal([_candidates(found) for found in batch], ARRAY(Text)),
                literal([_proposal(found) for found in batch], ARRAY(Text)),
            )
            .table_valued(
                column("id", Uuid),
                column("candidates", Text),
                column("proposal", Text),
            )
            .render_derived(name="sent")
        )
        await session.execute(
            update(draft_items)
            .where(draft_items.c.id == sent.c.id)
            .values(
                candidates=cast(sent.c.candidates, JSONB),
                proposed_decision=cast(sent.c.proposal, JSONB),
            )
        )


def _candidates(found: matching.Outcome) -> str:
    return json.dumps(
        [each.model_dump(mode="json", exclude_none=True) for each in found.candidates]
    )


def _proposal(found: matching.Outcome) -> str | None:
    if found.proposal is None:
        return None
    return found.proposal.model_dump_json(exclude_none=True)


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


async def _insert_account_refs(
    session: AsyncSession, draft_of: DraftOf, accounts: Sequence[DraftAccount]
) -> dict[str, UUID]:
    """The account of each ref mapped to one of the owner's accounts. A suggested
    account the owner's row policies don't show is dropped."""
    if not accounts:
        return {}
    suggested = {
        account.suggested_account_id
        for account in accounts
        if account.suggested_account_id is not None
    }
    owned = await catalog.find_accounts(session, suggested) if suggested else {}
    mapped = {
        account.ref: account.suggested_account_id
        for account in accounts
        if account.suggested_account_id is not None
        and account.suggested_account_id in owned
    }
    await session.execute(
        import_account_refs.insert(),
        [
            {
                **_belonging(draft_of),
                "id": new_id(),
                "ref": account.ref,
                "label": account.label,
                "inferred": account.model_dump(mode="json", exclude=_ACCOUNT_COLUMNS),
                "mapped_account_id": mapped.get(account.ref),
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
) -> list[UUID]:
    """The draft items of one chunk, each with its ``issues``, and their evidence,
    from ``fragments``. A fragment the item cited with other excerpts is supported
    by its whole text. Returns the items' IDs, in order."""
    if not items:
        return []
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
                # Matching writes them once every item is in.
                "candidates": [],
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
    return item_ids


def _belonging(draft_of: DraftOf) -> dict[str, object]:
    return {
        "owner_id": draft_of.owner,
        "job_id": draft_of.job_id,
        "attempt_id": draft_of.attempt_id,
    }


@dataclass(frozen=True, slots=True)
class _StoredFragment:
    """A saved fragment of the attempt, as its chunk sent it, with its ID."""

    id: UUID
    fragment: Fragment


async def _fragments(
    session: AsyncSession, attempt_id: UUID, refs: Collection[str]
) -> dict[str, _StoredFragment]:
    """Each of the attempt's fragments named in ``refs``."""
    columns = [document_fragments.c[name] for name in _FRAGMENT_COLUMNS]
    found = await session.execute(
        select(document_fragments.c.id, *columns).where(
            document_fragments.c.attempt_id == attempt_id,
            document_fragments.c.ref == any_(_texts(refs)),
        )
    )
    return {
        row["ref"]: _StoredFragment(
            row["id"],
            Fragment.model_validate({name: row[name] for name in _FRAGMENT_COLUMNS}),
        )
        for row in found.mappings()
    }


def _texts(values: Collection[str]) -> BindParameter[Sequence[str]]:
    """One array parameter: an IN list takes one per value, of at most 65,535."""
    return literal(list(values), ARRAY(Text))

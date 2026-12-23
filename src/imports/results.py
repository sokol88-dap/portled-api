"""Queries on an attempt's extraction results, in the caller's owner transaction,
and the draft they make, with the issues of its checks and its matching, and what a
re-extraction keeps of the owner's review
(docs/import-pipeline.md#extraction-results-and-checkpoints,
docs/import-pipeline.md#validation-checks,
docs/import-pipeline.md#ledger-matching,
docs/import-pipeline.md#re-extraction)."""

import json
from collections import defaultdict
from collections.abc import AsyncIterator, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import batched
from typing import Any, Final
from uuid import UUID

import anyio.to_thread
from sqlalchemy import (
    BindParameter,
    Integer,
    Text,
    Uuid,
    any_,
    cast,
    column,
    func,
    literal,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from src.catalog import repository as catalog
from src.common.ids import OwnerId, new_id
from src.imports import drafts
from src.imports.core import matching
from src.imports.core.checks import DraftContext, ItemIssue, check_item, counted
from src.imports.core.facts import (
    Assets,
    ItemContext,
    ItemFacts,
    item_facts,
    reupload_key,
)
from src.imports.core.reconciliation import Reconciliation
from src.imports.core.rediff import (
    Extracted,
    Reviewed,
    as_stated,
    carried_over,
    extracted,
    rediff,
    remapped_accounts,
    restated_accounts,
)
from src.imports.core.results import (
    ChunkDraft,
    ChunkResult,
    DraftAccount,
    DraftItem,
    DraftMerge,
    DraftSection,
    Fragment,
    MergedItem,
    numbered,
)
from src.imports.core.review import with_edits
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
# The review of a draft that nobody has reviewed yet.
_UNREVIEWED: Final = Reviewed(edits={}, decisions={}, changed_since={})


@dataclass(frozen=True, slots=True)
class SavedChunk:
    """A chunk of the checkpoint, with what it hands on to the next one."""

    chunk_no: int
    digest: bytes
    locator: str
    carry_out: dict[str, Any]


@dataclass(frozen=True, slots=True)
class EarlierDraft:
    """The draft a re-extraction replaces: its attempt, and the import's revision
    when it was extracted again."""

    attempt_id: UUID
    revision: int


@dataclass(frozen=True, slots=True)
class DraftOf:
    """Where a merged draft belongs, and the one it ``replaces``, if the import was
    extracted before."""

    owner: OwnerId
    file_id: UUID
    job_id: UUID
    attempt_id: UUID
    replaces: EarlierDraft | None = None


@dataclass(frozen=True, slots=True)
class SavedDraft:
    """What the completion records of a saved draft."""

    item_count: int
    sections: tuple[DraftSection, ...]


@dataclass(frozen=True, slots=True)
class Reading:
    """An attempt's saved chunks, to be read again one at a time as its draft: with
    what an item is checked and matched against, ``mapped``, the owner's account of
    each mapped ref, and the owner's ``edits`` by ``seq``, laid over the items."""

    attempt_id: UUID
    chunk_count: int
    context: DraftContext
    mapped: Mapping[str, UUID]
    edits: Mapping[int, Mapping[str, object]]


async def save_draft(
    session: AsyncSession, draft_of: DraftOf, chunk_count: int
) -> SavedDraft:
    """Merge the attempt's chunks into draft items, with their evidence and the
    issues of their checks, and its account refs, and match the items. They start
    with what is left of the owner's review of the draft they replace, if there is
    one, whose missing items are withdrawn.

    The chunks are read one at a time, three times, so a large attempt's chunks are
    never all in memory: for the merged sections and accounts, which every item's
    checks need; then for each section's reconciliation; and last, with the
    fragments their items cite, for the items, written with their issues. Matching
    then holds the facts of every item at once, as any two may be one transfer or
    exchange. A re-extraction reads the chunks of both drafts once more, to compare
    their items.
    """
    merging = await _merged(session, draft_of.attempt_id, chunk_count)
    if draft_of.replaces is None:
        mapped = await _insert_account_refs(session, draft_of, merging.accounts, {})
        reading = _reading(draft_of.attempt_id, chunk_count, merging, mapped, edits={})
        reviewed = _UNREVIEWED
    else:
        reading, reviewed = await _compared(
            session, draft_of, chunk_count, merging, draft_of.replaces
        )
    reconciled = await _reconciled(session, reading)
    item_ids_by_seq: dict[int, UUID] = {}
    facts: list[ItemFacts] = []
    async for items in _items(session, reading):
        stored = await _fragments(session, reading.attempt_id, _cited(items))
        fragments = _as_sent(stored)
        issues = _issues(reading, reconciled, items, fragments)
        item_ids = [new_id() for _ in items]
        await _insert_items(
            session, draft_of, items, item_ids, stored, issues, reviewed
        )
        facts += await _facts(session, reading, items, item_ids, fragments)
        seqs = [entry.seq for entry in items]
        item_ids_by_seq |= zip(seqs, item_ids, strict=True)
    # Once every item is in, because each leg of a pair names the other.
    await drafts.store_new_decisions(session, reviewed.decisions, item_ids_by_seq)
    outcomes = await matched(session, draft_of.file_id, facts, reviewed.decisions)
    # A new item has no candidate and no proposal to replace.
    await store_matches(
        session, [found for found in outcomes if found.candidates or found.proposal]
    )
    return SavedDraft(len(item_ids_by_seq), merging.sections)


async def _compared(
    session: AsyncSession,
    draft_of: DraftOf,
    chunk_count: int,
    merging: DraftMerge,
    earlier: EarlierDraft,
) -> tuple[Reading, Reviewed]:
    """Compare the attempt's items with the ``earlier`` draft's, and withdraw those
    that are missing. Returns the draft as its owner has already mapped and edited
    it, and what is left of their review.

    An account the document states as before keeps the owner's mapping, so an item
    whose account they mapped still has the same one."""
    refs = await drafts.account_refs(session, earlier.attempt_id)
    before = await reading_of(
        session, earlier.attempt_id, drafts.mapped_accounts(refs), edits={}
    )
    restated = restated_accounts(
        before.context.accounts, {account.ref: account for account in merging.accounts}
    )
    kept = {ref: found for ref, found in before.mapped.items() if ref not in restated}
    mapped = await _insert_account_refs(session, draft_of, merging.accounts, kept)
    after = _reading(draft_of.attempt_id, chunk_count, merging, mapped, edits={})
    items = await _extracted(session, after)
    # As matching, it takes seconds for a large attempt.
    found = await anyio.to_thread.run_sync(
        rediff, await _extracted(session, before), items
    )
    if await drafts.has_withdrawn(session, draft_of.job_id):
        # An item that looks new may be a withdrawn one that is back, which the
        # ``earlier`` draft doesn't show, and the owner may have refused it.
        others = {item.seq for item in items} - found.unchanged.keys()
        found = replace(found, changed=frozenset(others))
    draft = await drafts.read_draft(session, earlier.attempt_id)
    await drafts.withdraw(session, [draft.item_ids[seq] for seq in found.withdrawn])
    reviewed = carried_over(
        found,
        Reviewed(draft.edits, draft.decisions, draft.changed_since),
        earlier.revision,
        restated | remapped_accounts(before.mapped, mapped),
    )
    return replace(after, edits=reviewed.edits), reviewed


async def _extracted(session: AsyncSession, reading: Reading) -> list[Extracted]:
    """Every item as a re-extraction compares it. ``reading`` has no edits."""
    stated = as_stated(reading.context.accounts)
    found: list[Extracted] = []
    async for items in _items(session, reading):
        stored = await _fragments(session, reading.attempt_id, _cited(items))
        fragments = _as_sent(stored)
        found += [
            extracted(entry, fragments, reading.mapped, stated) for entry in items
        ]
    return found


async def reading_of(
    session: AsyncSession,
    attempt_id: UUID,
    mapped: Mapping[str, UUID],
    edits: Mapping[int, Mapping[str, object]],
) -> Reading:
    """The draft of a completed attempt, as its owner has mapped and edited it."""
    chunk_count = await saved_count(session, attempt_id)
    merging = await _merged(session, attempt_id, chunk_count)
    return _reading(attempt_id, chunk_count, merging, mapped, edits)


async def recheck(session: AsyncSession, reading: Reading) -> set[UUID]:
    """Check every item and reconcile every section again, from the citations the
    extractor sent, which the stored evidence no longer tells apart. Writes the
    issues that changed, and returns the items they changed on."""
    reconciled = await _reconciled(session, reading)
    changed: set[UUID] = set()
    async for items in _items(session, reading):
        stored = await _fragments(session, reading.attempt_id, _cited(items))
        issues = _issues(reading, reconciled, items, _as_sent(stored))
        seqs = [entry.seq for entry in items]
        changed |= await _store_issues(session, reading.attempt_id, seqs, issues)
    return changed


async def stated_items(session: AsyncSession, reading: Reading) -> dict[int, DraftItem]:
    """Every item as its owner has edited it, by ``seq``."""
    return {
        entry.seq: entry.item
        async for items in _items(session, reading)
        for entry in items
    }


async def facts_of(
    session: AsyncSession, reading: Reading, item_ids: Mapping[int, UUID]
) -> dict[int, ItemFacts]:
    """What matching reads of every item, by ``seq``. ``item_ids`` names them."""
    facts: list[ItemFacts] = []
    async for items in _items(session, reading):
        stored = await _fragments(session, reading.attempt_id, _cited(items))
        ids = [item_ids[entry.seq] for entry in items]
        facts += await _facts(session, reading, items, ids, _as_sent(stored))
    return {item.seq: item for item in facts}


async def _merged(
    session: AsyncSession, attempt_id: UUID, chunk_count: int
) -> DraftMerge:
    merging = DraftMerge()
    for chunk_no in range(1, chunk_count + 1):
        merging.add(await _chunk_draft(session, attempt_id, chunk_no))
    return merging


def _reading(
    attempt_id: UUID,
    chunk_count: int,
    merging: DraftMerge,
    mapped: Mapping[str, UUID],
    edits: Mapping[int, Mapping[str, object]],
) -> Reading:
    context = DraftContext(
        sections={section.ref: section for section in merging.sections},
        accounts={account.ref: account for account in merging.accounts},
        mapped_refs=frozenset(mapped),
    )
    return Reading(attempt_id, chunk_count, context, mapped, edits)


async def _items(
    session: AsyncSession, reading: Reading
) -> AsyncIterator[list[MergedItem]]:
    """The items of each chunk in turn, as the owner has edited them."""
    earlier = 0
    for chunk_no in range(1, reading.chunk_count + 1):
        chunk = await _chunk_draft(session, reading.attempt_id, chunk_no)
        items = numbered(chunk, earlier)
        earlier += len(items)
        yield [with_edits(entry, reading.edits.get(entry.seq, {})) for entry in items]


async def _reconciled(
    session: AsyncSession, reading: Reading
) -> dict[int, list[ItemIssue]]:
    """The issues of the sections' reconciliation, by item ``seq``."""
    reconciliation = Reconciliation(reading.context.sections)
    async for items in _items(session, reading):
        for entry in items:
            reconciliation.add(
                entry, counted(entry.item, reading.context, entry.edited)
            )
    return reconciliation.issues()


def _issues(
    reading: Reading,
    reconciled: Mapping[int, list[ItemIssue]],
    items: Sequence[MergedItem],
    fragments: Mapping[str, Fragment],
) -> list[list[ItemIssue]]:
    """Each item's issues: those of its checks, then of its reconciliation."""
    return [
        [
            *check_item(entry.item, fragments, reading.context, entry.edited),
            *reconciled.get(entry.seq, []),
        ]
        for entry in items
    ]


async def _facts(
    session: AsyncSession,
    reading: Reading,
    items: Sequence[MergedItem],
    item_ids: Sequence[UUID],
    fragments: Mapping[str, Fragment],
) -> list[ItemFacts]:
    """What matching reads of the items, whose IDs are ``item_ids``, in order."""
    context = ItemContext(
        reading.context,
        reading.mapped,
        await assets_named(session, (entry.item for entry in items)),
    )
    return [
        item_facts(item_id, entry, fragments, context)
        for item_id, entry in zip(item_ids, items, strict=True)
    ]


async def assets_named(session: AsyncSession, items: Iterable[DraftItem]) -> Assets:
    """The owner's assets that the items name."""
    currencies: set[str] = set()
    hints: set[str] = set()
    for item in items:
        if item.currency is not None:
            currencies.add(item.currency)
        if item.asset_hint is not None:
            hints.add(item.asset_hint)
    return Assets(
        fiat=await catalog.fiat_asset_ids(session, currencies),
        identified=await catalog.identified_assets(session, hints),
    )


async def matched(
    session: AsyncSession,
    file_id: UUID,
    items: Sequence[ItemFacts],
    decisions: Mapping[int, matching.Decision],
) -> list[matching.Outcome]:
    """Each item's candidates and proposal, from the owner's records, given what the
    owner has decided: any two items may be one transfer, or claim one record."""
    linked = [each.target for each in decisions.values() if each.target is not None]
    records = await _records(session, file_id, matching.searches(items), linked)
    # Seconds of work for a large attempt, so in a worker thread, which gets plain
    # values and never the session.
    return await anyio.to_thread.run_sync(matching.match, items, records, decisions)


async def _records(
    session: AsyncSession,
    file_id: UUID,
    wanted: matching.Searches,
    linked: Sequence[matching.Target],
) -> matching.Records:
    """The owner's records that could concern the items, and those the owner has
    ``linked`` items to, read in the owner's context, so never another owner's."""
    committed = await _committed(session, file_id)
    targets: defaultdict[matching.TargetKind, set[UUID]] = defaultdict(set)
    for target in [*(record.target for record in committed), *linked]:
        targets[target.kind].add(target.id)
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
    record its evidence is linked to.

    Each table is looked up on its own, by an array of IDs
    (docs/import-pipeline.md#matching-after-a-bulk-commit). One statement reads every
    link, so a commit made meanwhile is seen whole or not at all. The other rows
    never change once an import has extracted them.
    """
    of_the_file = await session.scalars(
        select(evidence_refs.c.id).where(evidence_refs.c.file_id == file_id)
    )
    target_id = func.coalesce(
        evidence_links.c.operation_id,
        evidence_links.c.balance_snapshot_id,
        evidence_links.c.deposit_terms_id,
    )
    links = (
        await session.execute(
            select(
                evidence_links.c.evidence_ref_id,
                evidence_links.c.target_kind,
                target_id.label("target_id"),
            ).where(evidence_links.c.evidence_ref_id == any_(_uuids(of_the_file.all())))
        )
    ).all()
    found = await session.execute(
        select(
            evidence_refs.c.id,
            evidence_refs.c.draft_item_id,
            evidence_refs.c.fragment_id,
        ).where(
            evidence_refs.c.id == any_(_uuids({link.evidence_ref_id for link in links}))
        )
    )
    cited = {row.id: (row.draft_item_id, row.fragment_id) for row in found}
    # Read as a stream: a file may have committed as many records as it has items.
    items = await session.stream(
        select(
            draft_items.c.id,
            draft_items.c.kind,
            draft_items.c.type,
            draft_items.c.fields,
        ).where(draft_items.c.id == any_(_uuids({item for item, _ in cited.values()})))
    )
    keys = {row.id: reupload_key(row.kind, row.type, row.fields) async for row in items}
    fragments = await session.execute(
        select(document_fragments.c.id, document_fragments.c.locator).where(
            document_fragments.c.id
            == any_(_uuids({fragment for _, fragment in cited.values()}))
        )
    )
    places = {row.id: row.locator for row in fragments}
    locators: defaultdict[tuple[UUID, matching.Target], set[str]] = defaultdict(set)
    for link in links:
        item_id, fragment_id = cited[link.evidence_ref_id]
        target = matching.Target(matching.TargetKind(link.target_kind), link.target_id)
        locators[item_id, target].add(places[fragment_id])
    return [
        matching.Committed(keys[item_id], target, frozenset(found_at))
        for (item_id, target), found_at in locators.items()
    ]


async def _store_issues(
    session: AsyncSession,
    attempt_id: UUID,
    seqs: Sequence[int],
    issues: Sequence[Sequence[ItemIssue]],
) -> set[UUID]:
    """Write the issues of the items that have others now. Returns those items."""
    sent = (
        func.unnest(
            literal(list(seqs), ARRAY(Integer)),
            literal([json.dumps(_stored(found)) for found in issues], ARRAY(Text)),
        )
        .table_valued(column("seq", Integer), column("issues", Text))
        .render_derived(name="sent")
    )
    found_now = cast(sent.c.issues, JSONB)
    changed = await session.scalars(
        update(draft_items)
        .where(
            draft_items.c.attempt_id == attempt_id,
            draft_items.c.seq == sent.c.seq,
            draft_items.c.issues != found_now,
        )
        .values(issues=found_now)
        .returning(draft_items.c.id)
    )
    return set(changed)


def _stored(issues: Sequence[ItemIssue]) -> list[dict[str, object]]:
    return [issue.model_dump(mode="json", exclude_none=True) for issue in issues]


async def store_matches(
    session: AsyncSession, outcomes: Sequence[matching.Outcome]
) -> set[UUID]:
    """Write the candidates and the proposal of each item that has others now.
    Returns those items."""
    changed: set[UUID] = set()
    # The last batch is the rest, so it may be shorter.
    for batch in batched(outcomes, _WRITE_BATCH, strict=False):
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
        candidates = cast(sent.c.candidates, JSONB)
        proposal = cast(sent.c.proposal, JSONB)
        changed.update(
            await session.scalars(
                update(draft_items)
                .where(
                    draft_items.c.id == sent.c.id,
                    or_(
                        draft_items.c.candidates != candidates,
                        draft_items.c.proposed_decision.is_distinct_from(proposal),
                    ),
                )
                .values(candidates=candidates, proposed_decision=proposal)
                .returning(draft_items.c.id)
            )
        )
    return changed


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
    session: AsyncSession,
    draft_of: DraftOf,
    accounts: Sequence[DraftAccount],
    kept: Mapping[str, UUID],
) -> dict[str, UUID]:
    """The account of each ref mapped to one of the owner's accounts. ``kept`` are
    the mappings of the draft before, which win over a suggestion, and may name refs
    that the document's list of accounts lacks. A suggested account the owner's row
    policies don't show is dropped."""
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
    } | dict(kept)
    listed = {account.ref for account in accounts}
    rows: list[tuple[str, str | None, dict[str, object]]] = [
        *(
            (
                account.ref,
                account.label,
                account.model_dump(mode="json", exclude=_ACCOUNT_COLUMNS),
            )
            for account in accounts
        ),
        *((ref, None, {}) for ref in kept if ref not in listed),
    ]
    if rows:
        await session.execute(
            import_account_refs.insert(),
            [
                {
                    **_belonging(draft_of),
                    "id": new_id(),
                    "ref": ref,
                    "label": label,
                    "inferred": inferred,
                    "mapped_account_id": mapped.get(ref),
                }
                for ref, label, inferred in rows
            ],
        )
    return mapped


async def _insert_items(
    session: AsyncSession,
    draft_of: DraftOf,
    items: Sequence[MergedItem],
    item_ids: Sequence[UUID],
    fragments: Mapping[str, _StoredFragment],
    issues: Sequence[Sequence[ItemIssue]],
    reviewed: Reviewed,
) -> None:
    """The draft items of one chunk as they were extracted, each with its ID, its
    ``issues`` and the edits ``reviewed`` keeps, and their evidence, from
    ``fragments``. A fragment the item cited with other excerpts is supported by its
    whole text."""
    if not items:
        return
    await session.execute(
        draft_items.insert(),
        [
            {
                **_belonging(draft_of),
                "id": item_id,
                "seq": entry.seq,
                "chunk_no": entry.chunk_no,
                "section_ref": item.section_ref,
                "kind": item.kind,
                "type": item.type,
                "account_ref": item.account_ref,
                "fields": item.model_dump(mode="json", exclude=_KEPT_APART),
                "edits": reviewed.edits.get(entry.seq, {}),
                "changed_since_revision": reviewed.changed_since.get(entry.seq),
                "issues": _stored(item_issues),
                # Matching writes them once every item is in.
                "candidates": [],
            }
            for item_id, entry, item_issues in zip(item_ids, items, issues, strict=True)
            for item in [entry.extracted or entry.item]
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
    """A saved fragment of the attempt, as its chunk sent it, with its ID."""

    id: UUID
    fragment: Fragment


def _as_sent(stored: Mapping[str, _StoredFragment]) -> dict[str, Fragment]:
    return {ref: found.fragment for ref, found in stored.items()}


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


def _uuids(values: Collection[UUID]) -> BindParameter[Sequence[UUID]]:
    return literal(list(values), ARRAY(Uuid))

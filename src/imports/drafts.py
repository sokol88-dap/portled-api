"""Queries on the draft items under review and the accounts they name, in the
caller's owner transaction (docs/import-pipeline.md#review)."""

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import batched
from typing import Any, Final
from uuid import UUID

from sqlalchemy import (
    BindParameter,
    Boolean,
    ColumnElement,
    Integer,
    Row,
    Select,
    Text,
    Uuid,
    any_,
    case,
    column,
    func,
    literal,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from src.common.ids import OwnerId, new_id
from src.imports.core.checks import Severity
from src.imports.core.commit import Standing
from src.imports.core.matching import (
    TARGET_KINDS,
    Decision,
    ProposedDecision,
    Target,
)
from src.imports.core.review import ItemStatus
from src.imports.tables import (
    document_fragments,
    draft_items,
    evidence_links,
    evidence_refs,
    import_account_refs,
)

# The decided items written by one statement.
_WRITE_BATCH: Final = 1000


@dataclass(frozen=True, slots=True)
class AccountRef:
    """An account the import names. ``currency`` is the one the document states."""

    ref: str
    label: str | None
    currency: str | None
    account_id: UUID | None


@dataclass(frozen=True, slots=True)
class Draft:
    """An attempt's items by ``seq``, with what their owner has said of them."""

    item_ids: dict[int, UUID] = field(default_factory=dict[int, UUID])
    seqs: dict[UUID, int] = field(default_factory=dict[UUID, int])
    edits: dict[int, dict[str, object]] = field(
        default_factory=dict[int, dict[str, object]]
    )
    decisions: dict[int, Decision] = field(default_factory=dict[int, Decision])
    changed_since: dict[int, int] = field(default_factory=dict[int, int])


@dataclass(frozen=True, slots=True)
class StoredEvidence:
    """The fields an evidence ref supports, with its excerpt and its fragment's
    place in the document."""

    fields: list[str]
    excerpt: str
    locator: str
    page: int | None
    bbox: dict[str, str] | None
    sheet: str | None
    cell_range: str | None
    row_start: int | None
    row_end: int | None


@dataclass(frozen=True, slots=True)
class StoredItem:
    """A draft item as it is stored, with its evidence in the document's order.
    ``fields`` holds every extracted field."""

    id: UUID
    seq: int
    status: ItemStatus
    fields: dict[str, Any]
    edits: dict[str, Any]
    issues: list[dict[str, Any]]
    candidates: list[dict[str, Any]]
    proposal: dict[str, Any] | None
    decision: str | None
    target_id: UUID | None
    with_item_id: UUID | None
    reason: str | None
    adopt_as_opening: bool
    decided_revision: int | None
    changed_since_revision: int | None
    evidence: Sequence[StoredEvidence]

    def stated(self, name: str) -> Any:
        """The field as the owner has edited it."""
        return self.edits.get(name, self.fields.get(name))


def _edited(name: str, extracted: ColumnElement[Any]) -> ColumnElement[Any]:
    """The field as the owner has edited it: a cleared one is NULL, not as
    extracted."""
    edits = draft_items.c.edits
    return case((edits.has_key(name), edits[name].astext), else_=extracted)


_KIND = _edited("kind", draft_items.c.kind)
_ACCOUNT_REF = _edited("account_ref", draft_items.c.account_ref)
_COUNTER_ACCOUNT_REF = _edited(
    "counter_account_ref", draft_items.c.fields["counter_account_ref"].astext
)


async def account_refs(
    session: AsyncSession, attempt_id: UUID
) -> dict[str, AccountRef]:
    """Every account the attempt's items name, or its owner added, in order."""
    found = await session.execute(
        select(
            import_account_refs.c.ref,
            import_account_refs.c.label,
            import_account_refs.c.inferred["currency"].astext.label("currency"),
            import_account_refs.c.mapped_account_id,
        )
        .where(import_account_refs.c.attempt_id == attempt_id)
        .order_by(import_account_refs.c.ref)
    )
    return {
        row.ref: AccountRef(row.ref, row.label, row.currency, row.mapped_account_id)
        for row in found
    }


def mapped_accounts(refs: Mapping[str, AccountRef]) -> dict[str, UUID]:
    """The owner's account of each ref that is mapped to one."""
    return {
        ref.ref: ref.account_id for ref in refs.values() if ref.account_id is not None
    }


async def map_account_ref(
    session: AsyncSession, attempt_id: UUID, ref: str, account_id: UUID
) -> None:
    await session.execute(
        update(import_account_refs)
        .where(
            import_account_refs.c.attempt_id == attempt_id,
            import_account_refs.c.ref == ref,
        )
        .values(mapped_account_id=account_id)
    )


async def add_account_ref(
    session: AsyncSession,
    owner: OwnerId,
    job_id: UUID,
    attempt_id: UUID,
    ref: str,
    account_id: UUID,
) -> None:
    """An account the owner names that the document doesn't."""
    await session.execute(
        import_account_refs.insert().values(
            owner_id=owner,
            id=new_id(),
            job_id=job_id,
            attempt_id=attempt_id,
            ref=ref,
            inferred={},
            mapped_account_id=account_id,
        )
    )


async def items_naming(session: AsyncSession, attempt_id: UUID, ref: str) -> set[UUID]:
    """The items on either side of which the account stands."""
    return set(
        await session.scalars(
            select(draft_items.c.id).where(
                draft_items.c.attempt_id == attempt_id,
                or_(_ACCOUNT_REF == ref, _COUNTER_ACCOUNT_REF == ref),
            )
        )
    )


async def read_draft(session: AsyncSession, attempt_id: UUID) -> Draft:
    """Read as a stream: an attempt holds up to 500,000 items."""
    rows = await session.stream(
        select(
            draft_items.c.id,
            draft_items.c.seq,
            _KIND.label("kind"),
            draft_items.c.edits,
            draft_items.c.decision,
            draft_items.c.decision_target_id,
            draft_items.c.decision_with_item_id,
            draft_items.c.decision_reason,
            draft_items.c.decided_revision,
            draft_items.c.adopt_as_opening,
            draft_items.c.changed_since_revision,
        ).where(draft_items.c.attempt_id == attempt_id)
    )
    draft = Draft()
    decided: list[Row[*tuple[Any, ...]]] = []
    async for row in rows:
        draft.item_ids[row.seq] = row.id
        draft.seqs[row.id] = row.seq
        if row.edits:
            draft.edits[row.seq] = row.edits
        if row.changed_since_revision is not None:
            draft.changed_since[row.seq] = row.changed_since_revision
        if row.decision is not None:
            decided.append(row)
    for row in decided:
        target, partner = row.decision_target_id, row.decision_with_item_id
        draft.decisions[row.seq] = Decision(
            decision=row.decision,
            revision=row.decided_revision,
            target=None if target is None else Target(TARGET_KINDS[row.kind], target),
            with_seq=None if partner is None else draft.seqs[partner],
            reason=row.decision_reason,
            adopt_as_opening=row.adopt_as_opening,
        )
    return draft


async def standing_items(
    session: AsyncSession, attempt_id: UUID
) -> dict[int, Standing]:
    """What the last checks and matching left of every item, by ``seq``. An item that
    a re-extraction changed is blocked like one with a blocking issue: its owner has
    to decide on it."""
    blocking = or_(
        draft_items.c.issues.contains([{"severity": Severity.BLOCKING}]),
        draft_items.c.changed_since_revision.is_not(None),
    )
    rows = await session.stream(
        select(
            draft_items.c.seq,
            draft_items.c.id,
            _KIND.label("kind"),
            blocking.label("is_blocked"),
            draft_items.c.proposed_decision,
        ).where(draft_items.c.attempt_id == attempt_id)
    )
    return {
        row.seq: Standing(
            row.id,
            row.kind,
            row.is_blocked,
            None
            if row.proposed_decision is None
            else ProposedDecision.model_validate(row.proposed_decision),
        )
        async for row in rows
    }


async def store_new_decisions(
    session: AsyncSession,
    decisions: Mapping[int, Decision],
    item_ids: Mapping[int, UUID],
) -> None:
    """Store the decisions, by ``seq``, of undecided items: those a commit makes for
    its owner, and those a re-extraction keeps."""
    # The last batch is the rest, so it may be shorter.
    for batch in batched(decisions.items(), _WRITE_BATCH, strict=False):
        columns = {
            item_ids[seq]: _decision_columns(decision, item_ids)
            for seq, decision in batch
        }
        sent = (
            func.unnest(
                literal(list(columns), ARRAY(Uuid)),
                literal([each["decision"] for each in columns.values()], ARRAY(Text)),
                literal(
                    [each["decision_target_id"] for each in columns.values()],
                    ARRAY(Uuid),
                ),
                literal(
                    [each["decision_with_item_id"] for each in columns.values()],
                    ARRAY(Uuid),
                ),
                literal(
                    [each["decision_reason"] for each in columns.values()],
                    ARRAY(Text),
                ),
                literal(
                    [each["decided_revision"] for each in columns.values()],
                    ARRAY(Integer),
                ),
                literal(
                    [each["adopt_as_opening"] for each in columns.values()],
                    ARRAY(Boolean),
                ),
            )
            .table_valued(
                column("id", Uuid),
                column("decision", Text),
                column("target_id", Uuid),
                column("with_item_id", Uuid),
                column("reason", Text),
                column("revision", Integer),
                column("adopt_as_opening", Boolean),
            )
            .render_derived(name="sent")
        )
        await session.execute(
            update(draft_items)
            .where(draft_items.c.id == sent.c.id)
            .values(
                status=ItemStatus.DECIDED,
                decision=sent.c.decision,
                decision_target_id=sent.c.target_id,
                decision_with_item_id=sent.c.with_item_id,
                decision_reason=sent.c.reason,
                decided_revision=sent.c.revision,
                adopt_as_opening=sent.c.adopt_as_opening,
            )
        )


async def has_withdrawn(session: AsyncSession, job_id: UUID) -> bool:
    """Whether an extraction of the job has withdrawn an item of the one before."""
    found = await session.scalar(
        select(draft_items.c.id)
        .where(
            draft_items.c.job_id == job_id,
            draft_items.c.status == ItemStatus.WITHDRAWN,
        )
        .limit(1)
    )
    return found is not None


async def withdraw(session: AsyncSession, item_ids: Collection[UUID]) -> None:
    """Mark the items of an earlier attempt that the latest one no longer has. Each
    keeps its decision, for its owner to read."""
    await session.execute(
        update(draft_items)
        .where(draft_items.c.id == any_(_ids(item_ids)))
        .values(status=ItemStatus.WITHDRAWN)
    )


async def link_evidence(
    session: AsyncSession, owner: OwnerId, targets: Mapping[UUID, Target]
) -> None:
    """Link every piece of evidence of each item to the record it supports."""
    if not targets:
        return
    evidence = await session.execute(
        select(evidence_refs.c.id, evidence_refs.c.draft_item_id)
        .where(evidence_refs.c.draft_item_id == any_(_ids(targets)))
        .order_by(evidence_refs.c.id)
    )
    # Each row names one column of the three, so every row has the other two too.
    columns = {kind: f"{kind}_id" for kind in TARGET_KINDS.values()}
    await session.execute(
        evidence_links.insert(),
        [
            {
                "owner_id": owner,
                "id": new_id(),
                "evidence_ref_id": evidence_ref_id,
                "target_kind": targets[item_id].kind,
                **{
                    column: targets[item_id].id
                    if kind == targets[item_id].kind
                    else None
                    for kind, column in columns.items()
                },
            }
            for evidence_ref_id, item_id in evidence
        ],
    )


async def store_edits(
    session: AsyncSession, item_id: UUID, edits: Mapping[str, object]
) -> None:
    await session.execute(
        update(draft_items).where(draft_items.c.id == item_id).values(edits=edits)
    )


async def store_decisions(
    session: AsyncSession, draft: Draft, decisions: Mapping[int, Decision]
) -> set[UUID]:
    """Write the decisions that differ from the draft's. Returns their items."""
    earlier = draft.decisions
    changed = {
        seq
        for seq in earlier.keys() | decisions.keys()
        if earlier.get(seq) != decisions.get(seq)
    }
    for seq in changed:
        await session.execute(
            update(draft_items)
            .where(draft_items.c.id == draft.item_ids[seq])
            .values(**_decision_columns(decisions.get(seq), draft.item_ids))
        )
    return {draft.item_ids[seq] for seq in changed}


def _decision_columns(
    decision: Decision | None, item_ids: Mapping[int, UUID]
) -> dict[str, object]:
    if decision is None:
        return {
            "status": ItemStatus.PENDING,
            "decision": None,
            "decision_target_id": None,
            "decision_with_item_id": None,
            "decision_reason": None,
            "decided_revision": None,
            "adopt_as_opening": False,
        }
    return {
        "status": ItemStatus.DECIDED,
        "decision": decision.decision,
        "decision_target_id": decision.target and decision.target.id,
        "decision_with_item_id": decision.with_seq and item_ids[decision.with_seq],
        "decision_reason": decision.reason,
        "decided_revision": decision.revision,
        "adopt_as_opening": decision.adopt_as_opening,
    }


async def list_items(
    session: AsyncSession,
    attempt_id: UUID,
    *,
    kind: str | None,
    status: ItemStatus | None,
    after: tuple[int, UUID] | None,
    limit: int,
) -> list[StoredItem]:
    """Up to ``limit + 1`` items after ``after``, in (seq, id) order."""
    query = _items(attempt_id)
    if kind is not None:
        query = query.where(_KIND == kind)
    if status is not None:
        query = query.where(draft_items.c.status == status)
    if after is not None:
        query = query.where(tuple_(draft_items.c.seq, draft_items.c.id) > after)
    return await _stored_items(session, query.limit(limit + 1))


async def find_items(
    session: AsyncSession, attempt_id: UUID, item_ids: Collection[UUID]
) -> list[StoredItem]:
    """Those of ``item_ids`` that are the attempt's, in the document's order."""
    return await _stored_items(
        session, _items(attempt_id).where(draft_items.c.id == any_(_ids(item_ids)))
    )


def _items(attempt_id: UUID) -> Select[*tuple[Any, ...]]:
    return (
        select(draft_items)
        .where(draft_items.c.attempt_id == attempt_id)
        .order_by(draft_items.c.seq, draft_items.c.id)
    )


async def _stored_items(
    session: AsyncSession, query: Select[*tuple[Any, ...]]
) -> list[StoredItem]:
    rows = (await session.execute(query)).all()
    evidence = await _evidence(session, [row.id for row in rows])
    return [
        StoredItem(
            id=row.id,
            seq=row.seq,
            status=ItemStatus(row.status),
            fields={
                "kind": row.kind,
                "type": row.type,
                "account_ref": row.account_ref,
                **row.fields,
            },
            edits=row.edits,
            issues=row.issues,
            candidates=row.candidates,
            proposal=row.proposed_decision,
            decision=row.decision,
            target_id=row.decision_target_id,
            with_item_id=row.decision_with_item_id,
            reason=row.decision_reason,
            adopt_as_opening=row.adopt_as_opening,
            decided_revision=row.decided_revision,
            changed_since_revision=row.changed_since_revision,
            evidence=evidence[row.id],
        )
        for row in rows
    ]


async def _evidence(
    session: AsyncSession, item_ids: Collection[UUID]
) -> defaultdict[UUID, list[StoredEvidence]]:
    """By item. The IDs are in the order the completion wrote them, which is the
    citations'."""
    rows = await session.execute(
        select(
            evidence_refs.c.draft_item_id,
            evidence_refs.c.fields,
            evidence_refs.c.excerpt,
            document_fragments.c.locator,
            document_fragments.c.page,
            document_fragments.c.bbox,
            document_fragments.c.sheet,
            document_fragments.c.cell_range,
            document_fragments.c.row_start,
            document_fragments.c.row_end,
        )
        .join(
            document_fragments, document_fragments.c.id == evidence_refs.c.fragment_id
        )
        .where(evidence_refs.c.draft_item_id == any_(_ids(item_ids)))
        .order_by(evidence_refs.c.id)
    )
    found: defaultdict[UUID, list[StoredEvidence]] = defaultdict(list)
    for item_id, *supported in rows:
        found[item_id].append(StoredEvidence(*supported))
    return found


def _ids(item_ids: Collection[UUID]) -> BindParameter[Sequence[UUID]]:
    return literal(list(item_ids), ARRAY(Uuid))

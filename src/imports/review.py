"""The owner's review of an import's draft items (docs/import-pipeline.md#review)."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Final
from uuid import UUID

from pydantic import MISSING
from sqlalchemy.ext.asyncio import AsyncSession

from src.catalog import repository as catalog
from src.common import errors
from src.common.errors import (
    CandidateAlreadyLinked,
    ImportNotInReview,
    InvalidField,
    InvalidFields,
    NotFound,
)
from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork
from src.imports import drafts, repository, results, schemas
from src.imports.core.facts import ItemFacts
from src.imports.core.matching import (
    TARGET_KINDS,
    Decision,
    Outcome,
    Target,
    TargetKind,
)
from src.imports.core.review import (
    ItemStatus,
    decide,
    is_linked_elsewhere,
    refusal,
    still_held,
)
from src.imports.core.stages import ImportStage
from src.imports.drafts import AccountRef, Draft, StoredItem
from src.ledger import repository as ledger
from src.ledger.core.corrections import refuse_stale_revision

# The decision each field goes with, and the fields their decision needs.
_TAKEN_BY: Final = {
    "target_id": "link",
    "with_item_id": "create",
    "reason": "skip",
    "adopt_as_opening": "create",
}
_NEEDED: Final = frozenset({"target_id", "reason"})


@dataclass(frozen=True, slots=True)
class Reviewed:
    """An accepted change: the import's new revision, the item, and every other
    item the change affected. ``refs`` are the accounts they name."""

    revision: int
    item: StoredItem
    affected: list[StoredItem]
    refs: Mapping[str, AccountRef]


async def list_items(
    uow: UnitOfWork,
    owner: OwnerId,
    import_id: UUID,
    filters: schemas.ItemFilters,
    after: tuple[int, UUID] | None,
) -> tuple[list[StoredItem], Mapping[str, AccountRef]]:
    """Up to ``filters.limit + 1`` items of the import's current attempt, or those
    that it withdrew from the one before, so the caller can tell if more follow, and
    the accounts they name."""
    async with uow.owner_transaction(owner, isolation="REPEATABLE READ") as session:
        found = await repository.find_import(session, import_id)
        if found is None:
            raise NotFound()
        attempt_id = found.attempt_id
        if attempt_id is not None and filters.status == ItemStatus.WITHDRAWN:
            attempt_id = await repository.draft_before(session, attempt_id)
        if attempt_id is None:
            return [], {}
        items = await drafts.list_items(
            session,
            attempt_id,
            kind=filters.kind,
            status=filters.status,
            after=after,
            limit=filters.limit,
        )
        return items, await drafts.account_refs(session, attempt_id)


async def change_item(
    uow: UnitOfWork,
    owner: OwnerId,
    import_id: UUID,
    item_id: UUID,
    change: schemas.ItemChange,
) -> Reviewed:
    """Apply one change to the item, then check and match again whatever it
    reaches, all in one transaction that holds the import's lock."""
    async with uow.owner_transaction(owner) as session:
        job = await repository.lock_import(session, import_id)
        if job is None or job.attempt_id is None:
            raise NotFound()
        found = await drafts.find_items(session, job.attempt_id, {item_id})
        if not found:
            raise NotFound()
        if job.stage != ImportStage.REVIEW:
            raise ImportNotInReview()
        if change.expected_revision is not MISSING:
            refuse_stale_revision(
                expected=change.expected_revision, current=job.revision
            )
        _refuse_contradictions(change)
        review = _Review(
            session=session,
            owner=owner,
            import_id=import_id,
            file_id=job.file_id,
            attempt_id=job.attempt_id,
            revision=job.revision + 1,
            draft=await drafts.read_draft(session, job.attempt_id),
            refs=await drafts.account_refs(session, job.attempt_id),
        )
        affected = await review.apply(found[0], change)
        await repository.record_revision(session, import_id, review.revision)
        items = await drafts.find_items(session, job.attempt_id, affected | {item_id})
    [item] = [each for each in items if each.id == item_id]
    others = [each for each in items if each.id != item_id]
    return Reviewed(review.revision, item, others, review.refs)


def _refuse_contradictions(change: schemas.ItemChange) -> None:
    """Refuse a body whose parts don't go together, or that changes nothing."""
    refused: list[tuple[str, str]] = []
    if not change.model_fields_set - {"expected_revision"}:
        refused.append(("", errors.MISSING))
    if change.edits is not MISSING and not change.edits.model_fields_set:
        refused.append(("edits", errors.MISSING))
    # Any decision may be the item's alone, apart from its partner.
    is_alone = change.with_item_id is None and change.decision is not MISSING
    for name, decision in _TAKEN_BY.items():
        is_sent = name in change.model_fields_set
        if change.decision == decision:
            if not is_sent and name in _NEEDED:
                refused.append((name, errors.MISSING))
        elif is_sent and not (name == "with_item_id" and is_alone):
            refused.append((name, errors.NOT_APPLICABLE))
    if refused:
        raise InvalidFields(*refused)


@dataclass(slots=True)
class _Review:
    """One change under the import's lock. ``revision`` is the one it makes.
    ``draft`` and ``refs`` are the attempt's items and accounts, with the change's
    edits and mapping once they are applied."""

    session: AsyncSession
    owner: OwnerId
    import_id: UUID
    file_id: UUID
    attempt_id: UUID
    revision: int
    draft: Draft
    refs: dict[str, AccountRef]

    async def apply(self, item: StoredItem, change: schemas.ItemChange) -> set[UUID]:
        """Returns the items that now differ from before."""
        affected: set[UUID] = set()
        restated = change.edits is not MISSING or change.account_id is not MISSING
        if restated:
            affected |= await self._restate(item, change)
        reading = await results.reading_of(
            self.session,
            self.attempt_id,
            drafts.mapped_accounts(self.refs),
            self.draft.edits,
        )
        decisions: Mapping[int, Decision] = self.draft.decisions
        if restated:
            affected |= await results.recheck(self.session, reading)
        facts = await results.facts_of(self.session, reading, self.draft.item_ids)
        if restated:
            decisions = still_held(decisions, facts)
        if change.decision is not MISSING:
            decisions = await self._decided(item, change, facts, decisions)
        # Written once, so an item that ends as it was is not affected.
        outcomes = await self._matched(facts, decisions)
        affected |= await results.store_matches(self.session, outcomes)
        return affected | await drafts.store_decisions(
            self.session, self.draft, decisions
        )

    async def _matched(
        self, facts: Mapping[int, ItemFacts], decisions: Mapping[int, Decision]
    ) -> list[Outcome]:
        return await results.matched(
            self.session, self.file_id, list(facts.values()), decisions
        )

    async def _restate(self, item: StoredItem, change: schemas.ItemChange) -> set[UUID]:
        """Lay the edits over the item, then map its account. Returns the items the
        mapping reaches."""
        edits = dict(item.edits)
        if change.edits is not MISSING:
            edits |= await self._edits(item, change.edits)
        mapped_ref: str | None = None
        if change.account_id is not MISSING:
            await self._refuse_foreign_account(change.account_id)
            item = replace(item, edits=edits)
            mapped_ref = item.stated("account_ref")
            known = self.refs.get(mapped_ref or "")
            if known is not None and known.account_id == change.account_id:
                # Mapped to it already: no item changes.
                mapped_ref = None
            elif mapped_ref is None:
                edits["account_ref"] = await self._ref_of(change.account_id, item)
            else:
                await self._map(mapped_ref, change.account_id)
        self.draft.edits[item.seq] = edits
        await drafts.store_edits(self.session, item.id, edits)
        if mapped_ref is None:
            return set()
        return await drafts.items_naming(self.session, self.attempt_id, mapped_ref)

    async def _edits(
        self, item: StoredItem, sent: schemas.ItemEdits
    ) -> dict[str, object]:
        """The edited fields in the contract's form."""
        edits: dict[str, object] = sent.model_dump(
            mode="json", exclude={"counter_account_id"}
        )
        if edits.get("components", ()) is None:
            edits["components"] = []
        for name in ("account_ref", "counter_account_ref"):
            # The item's own extracted ref may be missing from the document's list.
            own = {None, item.fields.get(name)}
            if edits.get(name) not in own and edits[name] not in self.refs:
                raise InvalidField(f"edits.{name}", errors.UNKNOWN_ACCOUNT_REF)
        if sent.counter_account_id is not MISSING:
            if "counter_account_ref" in edits:
                raise InvalidField("edits.counter_account_ref", errors.NOT_APPLICABLE)
            await self._refuse_foreign_account(sent.counter_account_id)
            edited = replace(item, edits={**item.edits, **edits})
            edits["counter_account_ref"] = await self._ref_of(
                sent.counter_account_id, edited
            )
        return edits

    async def _refuse_foreign_account(self, account_id: UUID) -> None:
        if await catalog.find_account(self.session, account_id) is None:
            raise NotFound()

    async def _ref_of(self, account_id: UUID, item: StoredItem) -> str:
        """The import's name for the owner's account. One the document has, unless
        it is for another currency, so the item is reconciled with the account's
        other rows. Otherwise a new one."""
        currency = item.stated("currency")
        for ref in self.refs.values():
            if ref.account_id == account_id and ref.currency in (None, currency):
                return ref.ref
        added = f"owner:{new_id()}"
        await self._map(added, account_id)
        return added

    async def _map(self, ref: str, account_id: UUID) -> None:
        """An item may name an account that the document's list of them lacks. Then
        the mapping adds it."""
        known = self.refs.get(ref)
        if known is None:
            await drafts.add_account_ref(
                self.session,
                self.owner,
                self.import_id,
                self.attempt_id,
                ref,
                account_id,
            )
            known = AccountRef(ref, None, None, account_id)
        else:
            await drafts.map_account_ref(self.session, self.attempt_id, ref, account_id)
        self.refs[ref] = replace(known, account_id=account_id)

    async def _decided(
        self,
        item: StoredItem,
        change: schemas.ItemChange,
        facts: Mapping[int, ItemFacts],
        decisions: Mapping[int, Decision],
    ) -> dict[int, Decision]:
        """The decisions once the item, with its partner if it has one, has the
        change's."""
        assert change.decision is not MISSING
        partner = await self._partner(item, change, facts, decisions)
        unit = (item.seq,) if partner is None else (item.seq, partner)
        target = None
        if change.target_id is not MISSING:
            kind = TARGET_KINDS[facts[item.seq].kind]
            target = await self._target(kind, change.target_id)
        decision = Decision(
            decision=change.decision,
            revision=self.revision,
            target=target,
            reason=None if change.reason is MISSING else change.reason,
            adopt_as_opening=change.adopt_as_opening is True,
        )
        refused = refusal(
            decision, facts[item.seq], None if partner is None else facts[partner]
        )
        if refused is not None:
            raise InvalidField(*refused)
        after = decide(decisions, unit, decision)
        if target is not None and is_linked_elsewhere(after, target, unit):
            raise CandidateAlreadyLinked()
        return after

    async def _partner(
        self,
        item: StoredItem,
        change: schemas.ItemChange,
        facts: Mapping[int, ItemFacts],
        decisions: Mapping[int, Decision],
    ) -> int | None:
        """The other leg the decision covers: the one the change names, or else the
        one the item is joined to, by the owner or by its proposal."""
        named = change.with_item_id
        if named is None:
            return None
        if named is not MISSING:
            if named not in self.draft.seqs:
                raise NotFound()
            return self.draft.seqs[named]
        if item.seq in decisions:
            return decisions[item.seq].with_seq
        if change.edits is MISSING and change.account_id is MISSING:
            joined = (item.proposal or {}).get("with_item_id")
            return None if joined is None else self.draft.seqs[UUID(joined)]
        # The change itself may have joined the item to another, or parted them.
        for outcome in await self._matched(facts, decisions):
            if outcome.item_id == item.id and outcome.proposal is not None:
                partner = outcome.proposal.with_item_id
                return None if partner is None else self.draft.seqs[partner]
        return None

    async def _target(self, kind: TargetKind, target_id: UUID) -> Target:
        """The owner's record of the kind the item states, still in force."""
        is_active: bool | None
        match kind:
            case TargetKind.OPERATION:
                is_active = await ledger.is_operation_active(self.session, target_id)
            case TargetKind.BALANCE_SNAPSHOT:
                is_active = await ledger.is_snapshot_active(self.session, target_id)
            case TargetKind.DEPOSIT_TERMS:
                found = await catalog.terms_accounts(self.session, {target_id})
                is_active = True if target_id in found else None
        if is_active is None:
            raise NotFound()
        if not is_active:
            raise InvalidField("target_id", errors.NOT_ACTIVE)
        return Target(kind, target_id)

"""The import commit (docs/import-pipeline.md#commit): a reviewed import becomes
ledger facts whole or not at all, and once.

Everything a commit posts goes through ``ledger/posting_handler.py`` and
``catalog/service.py``, the functions manual entry uses, in one owner transaction that
locks all it touches first, in the global order (docs/accounting.md#concurrency-and-
locking).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from http import HTTPStatus
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.catalog import repository as catalog
from src.catalog import service as catalog_service
from src.common.clock import Clock
from src.common.errors import (
    NOT_ACTIVE,
    ImportAlreadyCommitted,
    ImportNotInReview,
    InvalidFields,
    NotFound,
    UnresolvedItems,
)
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork
from src.imports import drafts, repository, results, schemas
from src.imports.core.commit import (
    Completion,
    NewTerms,
    Outdated,
    Posting,
    Standing,
    Stated,
    Unit,
    accepted,
    colliding_terms,
    completion,
    item_path,
    outdated,
    posting,
    reproposed,
    units,
)
from src.imports.core.commit_order import in_order
from src.imports.core.currencies import CURRENCIES
from src.imports.core.matching import SOURCE_SYSTEM, Decision, Target, TargetKind
from src.imports.core.stages import ImportStage
from src.ledger import idempotency, posting_handler
from src.ledger import repository as ledger
from src.ledger.core.commands import ImportSource, RecordSnapshot, Transfer
from src.ledger.core.corrections import StaleRevision, refuse_stale_revision
from src.ledger.core.invariants import LotAllocationConflict
from src.ledger.core.movements import LotAllocation, Movement
from src.ledger.core.posting import plan_operation
from src.ledger.core.records import SourceRef
from src.ledger.idempotency import Reply, keyed_post
from src.ledger.locking import LockedOperation, lock_for_posting, lock_operations

COMMITTED = HTTPStatus.OK


class _MatchesOutdated(Exception):
    """The owner's records changed since the import was last matched."""

    def __init__(self, changed: Outdated) -> None:
        super().__init__()
        self.changed = changed


async def commit(
    uow: UnitOfWork,
    clock: Clock,
    owner: OwnerId,
    import_id: UUID,
    request: schemas.CommitRequest,
    idempotency_key: str | None = None,
) -> Reply:
    """Post the import, or replay the reply its key already has.

    The key is claimed before any lock is taken (ADR-0013). It, the records and the
    reply commit together, so a refused commit leaves nothing: not even what it
    found out about the owner's records, which a second transaction then saves for
    the owner to review.
    """
    keyed = keyed_post(f"/imports/{import_id}/commit", idempotency_key, request)
    try:
        async with uow.owner_transaction(owner) as session:
            replayed = await idempotency.claim(session, owner, keyed)
            if replayed is not None:
                return replayed
            job = await _lock_reviewed(session, import_id)
            refuse_stale_revision(
                expected=request.expected_revision, current=job.revision
            )
            batch = await _read_batch(session, owner, import_id, job)
            committed = await batch.post()
            counts = committed.model_dump(
                include=set(schemas.CommitResult.model_fields)
            )
            await repository.record_commit(session, import_id, clock.now(), counts)
            reply = Reply(COMMITTED, committed.model_dump(mode="json"))
            await idempotency.record(session, owner, keyed, reply)
            return reply
    except _MatchesOutdated as found:
        undecided = found.changed.undecided
    except UnresolvedItems as found:
        # A record made since the last matching may be what the item waits for.
        undecided = found.item_ids
    revision, undecided = await _match_again(
        uow, owner, import_id, request.expected_revision, undecided
    )
    if undecided:
        raise UnresolvedItems(undecided)
    # Only a decided link's receipt changed. The decision stands, for the owner to
    # commit again at the new revision.
    raise StaleRevision(revision)


@dataclass(frozen=True, slots=True)
class _Reviewed:
    """An import in review, locked."""

    file_id: UUID
    attempt_id: UUID
    revision: int


async def _lock_reviewed(session: AsyncSession, import_id: UUID) -> _Reviewed:
    job = await repository.lock_import(session, import_id)
    if job is None:
        raise NotFound()
    if job.stage == ImportStage.COMMITTED:
        raise ImportAlreadyCommitted()
    if job.stage != ImportStage.REVIEW or job.attempt_id is None:
        raise ImportNotInReview()
    return _Reviewed(job.file_id, job.attempt_id, job.revision)


async def _match_again(
    uow: UnitOfWork,
    owner: OwnerId,
    import_id: UUID,
    expected_revision: int,
    undecided: tuple[UUID, ...],
) -> tuple[int, tuple[UUID, ...]]:
    """Store what matching finds now, as a new revision of the import if it differs.
    Returns the revision, and the items the owner has to look at, in the document's
    order: ``undecided``, and every other one whose proposal changed. A change made
    since the refused commit has matched the import already."""
    async with uow.owner_transaction(owner) as session:
        job = await _lock_reviewed(session, import_id)
        if job.revision != expected_revision:
            return job.revision, undecided
        draft = await drafts.read_draft(session, job.attempt_id)
        refs = await drafts.account_refs(session, job.attempt_id)
        reading = await results.reading_of(
            session, job.attempt_id, drafts.mapped_accounts(refs), draft.edits
        )
        facts = await results.facts_of(session, reading, draft.item_ids)
        outcomes = await results.matched(
            session, job.file_id, list(facts.values()), draft.decisions
        )
        standing = await drafts.standing_items(session, job.attempt_id)
        changed = reproposed(standing, draft.decisions, outcomes) | set(undecided)
        named = tuple(
            each.item_id
            for _, each in sorted(standing.items())
            if each.item_id in changed
        )
        if not await results.store_matches(session, outcomes):
            return job.revision, named
        await repository.record_revision(session, import_id, job.revision + 1)
        return job.revision + 1, named


async def _read_batch(
    session: AsyncSession, owner: OwnerId, import_id: UUID, job: _Reviewed
) -> _Batch:
    """The import's items with the decision that stands for each, and the records
    that those to be created become. A currency the owner hasn't used yet gets its
    asset now, before any other lock."""
    draft = await drafts.read_draft(session, job.attempt_id)
    standing = await drafts.standing_items(session, job.attempt_id)
    found = units(standing, draft.decisions)
    refs = await drafts.account_refs(session, job.attempt_id)
    reading = await results.reading_of(
        session, job.attempt_id, drafts.mapped_accounts(refs), draft.edits
    )
    items = await results.stated_items(session, reading)
    created = [
        items[seq] for unit in found if unit.decision == "create" for seq in unit.seqs
    ]
    await catalog.ensure_fiat_assets(
        session,
        owner,
        {item.currency for item in created if item.currency} & CURRENCIES,
    )
    assets = await results.assets_named(session, created)
    facts = await results.facts_of(session, reading, draft.item_ids)
    stated = {seq: Stated(item, facts[seq]) for seq, item in items.items()}
    imported = await repository.find_import(session, import_id)
    assert imported is not None
    # An upload may name its file nothing.
    source = imported.original_filename or SOURCE_SYSTEM
    postings: list[Posting] = []
    refused: list[tuple[str, str]] = []
    for unit in found:
        if unit.decision != "create":
            continue
        try:
            postings.append(posting(unit, stated, assets, source))
        except InvalidFields as refusal:
            refused.extend(refusal.fields)
    refused += colliding_terms(postings)
    if refused:
        raise InvalidFields(*refused)
    return _Batch(
        session,
        owner,
        import_id,
        job.file_id,
        job.revision,
        found,
        standing,
        draft.decisions,
        stated,
        postings,
    )


@dataclass(slots=True)
class _Batch:
    """An import about to be posted, under its lock. ``postings`` are the records of
    the units to create."""

    session: AsyncSession
    owner: OwnerId
    import_id: UUID
    file_id: UUID
    revision: int
    units: Sequence[Unit]
    standing: Mapping[int, Standing]
    decisions: Mapping[int, Decision]
    stated: Mapping[int, Stated]
    postings: Sequence[Posting]
    # The recorded transfers that a receipt completes, by ID, and their legs, which
    # the completions replace.
    transfers: dict[UUID, Transfer] = field(default_factory=dict[UUID, Transfer])
    replaced: list[Movement] = field(default_factory=list[Movement])

    async def post(self) -> schemas.Committed:
        """Lock everything, check that what the decisions rest on still holds, then
        post in order, and run the checks put off once at the end."""
        locked = await self._lock()
        await self._refuse_inactive(locked)
        await self._refuse_outdated()
        completions = [
            completion(unit, self.transfers[unit.target.id], self.stated)
            for unit in self.units
            if unit.receipt is not None and unit.target is not None
        ]
        postings = [*self.postings, *completions]
        fiat = await ledger.fiat_assets(self.session, _assets_of(postings))
        unexplained = await posting_handler.unexplained_openings(
            self.session,
            [
                each.record
                for each in postings
                if isinstance(each.record, RecordSnapshot)
                and each.record.purpose == "opening"
            ],
            [leg for each in postings for leg in each.legs],
            self.replaced,
        )
        deferred = posting_handler.DeferredChecks(unexplained=unexplained)
        created: dict[int, Target] = {}
        try:
            for each in in_order(postings, fiat, unexplained):
                recorded = await self._post(each, deferred)
                if recorded is not None:
                    created[each.seq] = recorded
            await posting_handler.refuse_deferred(self.session, deferred)
        except LotAllocationConflict as conflict:
            raise self._named(conflict, created) from None
        await self._link(created)
        await drafts.accept_proposals(
            self.session,
            accepted(self.units, self.revision),
            {seq: stated.facts.item_id for seq, stated in self.stated.items()},
        )
        return self._result(created)

    async def _lock(self) -> Mapping[UUID, LockedOperation]:
        """Lock the union of all the batch touches, in the global order: the import,
        which is locked already, operations, accounts, lots. Each posting then finds
        its rows locked, so a commit never waits for a row while it holds a later
        one (docs/accounting.md#concurrency-and-locking)."""
        links = [unit for unit in self.units if unit.target is not None]
        locked = await lock_operations(
            self.session, _targets(links, TargetKind.OPERATION)
        )
        accounts = {
            account_id for each in self.postings for account_id in each.accounts
        }
        accounts |= {
            facts.account_id
            for unit in links
            for seq in unit.seqs
            if (facts := self.stated[seq].facts).account_id is not None
        }
        observed = await ledger.active_snapshots(
            self.session, [], _targets(links, TargetKind.BALANCE_SNAPSHOT)
        )
        accounts |= {snapshot.account_id for snapshot in observed}
        lots: set[UUID] = set()
        for unit in links:
            target, receipt = unit.target, unit.receipt
            if target is None or receipt is None:
                continue
            found = locked.get(target.id)
            # Another revision than the one matched is outdated: it posts nothing.
            if found is None or found.current_revision != receipt.expected_revision:
                continue
            transfer = await ledger.recorded_transfer(self.session, target.id)
            legs = await ledger.current_movements(self.session, target.id)
            self.transfers[target.id] = transfer
            self.replaced += legs
            accounts |= plan_operation(transfer).accounts | {transfer.to_account_id}
            lots |= {lot for leg in legs for lot in _named_lots(leg.lots)}
        await lock_for_posting(self.session, accounts, lots)
        return locked

    async def _refuse_inactive(self, locked: Mapping[UUID, LockedOperation]) -> None:
        """Refuse the owner's link to a record that was voided or superseded since
        they decided it. A proposed one is outdated instead."""
        links = [unit for unit in self.units if unit.is_decided and unit.target]
        active = {found_id for found_id, each in locked.items() if each.active}
        observed = await ledger.active_snapshots(
            self.session, [], _targets(links, TargetKind.BALANCE_SNAPSHOT)
        )
        active |= {snapshot.id for snapshot in observed}
        # Terms are never superseded: a version sent again keeps its ID.
        active |= _targets(links, TargetKind.DEPOSIT_TERMS)
        refused = [
            (item_path(self.stated[seq].facts.item_id, "target_id"), NOT_ACTIVE)
            for unit in links
            if unit.target is not None and unit.target.id not in active
            for seq in unit.seqs
        ]
        if refused:
            raise InvalidFields(*refused)

    async def _refuse_outdated(self) -> None:
        """Match again, now that no other writer can change the records of these
        accounts (docs/import-pipeline.md#outdated-proposals)."""
        outcomes = await results.matched(
            self.session,
            self.file_id,
            [stated.facts for stated in self.stated.values()],
            self.decisions,
        )
        changed = outdated(self.units, self.standing, outcomes)
        if changed:
            raise _MatchesOutdated(changed)

    async def _post(
        self, each: Posting, deferred: posting_handler.DeferredChecks
    ) -> Target | None:
        """Post one record. Returns it, unless it completes one that exists."""
        source = ImportSource(self.import_id, each.document_date)
        try:
            match each.record:
                case NewTerms(account_id, terms):
                    accounts = await catalog.find_accounts(self.session, {account_id})
                    terms_id = await catalog_service.add_terms_version(
                        self.session, self.owner, accounts[account_id], terms, source
                    )
                    return Target(TargetKind.DEPOSIT_TERMS, terms_id)
                case RecordSnapshot():
                    snapshot_id = await posting_handler.record_snapshot(
                        self.session,
                        self.owner,
                        each.record,
                        source=source,
                        deferred=deferred,
                    )
                    return Target(TargetKind.BALANCE_SNAPSHOT, snapshot_id)
                case Completion(operation_id, correction):
                    await posting_handler.correct_operation(
                        self.session,
                        self.owner,
                        operation_id,
                        correction,
                        source=source,
                        deferred=deferred,
                    )
                    return None
                case command:
                    operation_id = await posting_handler.post_operation(
                        self.session,
                        self.owner,
                        command,
                        source=source,
                        deferred=deferred,
                    )
                    return Target(TargetKind.OPERATION, operation_id)
        except InvalidFields as refusal:
            raise InvalidFields(
                *((each.path(name), reason) for name, reason in refusal.fields)
            ) from None

    def _named(
        self, conflict: LotAllocationConflict, created: Mapping[int, Target]
    ) -> LotAllocationConflict:
        """The conflict, with the operations of this commit named by their items: they
        are rolled back, so nobody can look them up."""
        rolled_back = {target.id: seq for seq, target in created.items()}
        legs = {unit.seqs[0]: unit.seqs for unit in self.units}
        return LotAllocationConflict(
            tuple(each for each in conflict.operation_ids if each not in rolled_back),
            tuple(
                self.stated[seq].facts.item_id
                for each in conflict.operation_ids
                if each in rolled_back
                for seq in legs[rolled_back[each]]
            ),
        )

    async def _link(self, created: Mapping[int, Target]) -> None:
        """The evidence of each item supports its unit's record, and an operation has
        the external ID its item states at its account. The created operations come
        first, in the order they were posted."""
        records = {
            **created,
            **{unit.seqs[0]: unit.target for unit in self.units if unit.target},
        }
        legs = {unit.seqs[0]: unit.seqs for unit in self.units}
        evidence: dict[UUID, Target] = {}
        sources: list[SourceRef] = []
        for first, target in records.items():
            for seq in legs[first]:
                facts = self.stated[seq].facts
                evidence[facts.item_id] = target
                if (
                    target.kind == TargetKind.OPERATION
                    and facts.account_id is not None
                    and facts.external_id is not None
                ):
                    sources.append(
                        SourceRef(target.id, facts.account_id, facts.external_id)
                    )
        await drafts.link_evidence(self.session, self.owner, evidence)
        await ledger.record_external_ids(
            self.session, self.owner, SOURCE_SYSTEM, sources
        )

    def _result(self, created: Mapping[int, Target]) -> schemas.Committed:
        def count(decision: str) -> int:
            return sum(len(u.seqs) for u in self.units if u.decision == decision)

        def ids(kind: TargetKind) -> list[UUID]:
            return [target.id for target in created.values() if target.kind == kind]

        return schemas.Committed(
            created=count("create"),
            linked=count("link"),
            skipped=count("skip"),
            operation_ids=ids(TargetKind.OPERATION),
            snapshot_ids=ids(TargetKind.BALANCE_SNAPSHOT),
            terms_ids=ids(TargetKind.DEPOSIT_TERMS),
        )


def _targets(linked: Sequence[Unit], kind: TargetKind) -> set[UUID]:
    return {
        unit.target.id
        for unit in linked
        if unit.target is not None and unit.target.kind == kind
    }


def _assets_of(postings: Sequence[Posting]) -> set[UUID]:
    """The assets that the postings move, or adopt an opening of."""
    assets = {leg.asset_id for each in postings for leg in each.legs}
    return assets | {
        each.record.asset_id
        for each in postings
        if isinstance(each.record, RecordSnapshot)
    }


def _named_lots(allocations: Sequence[LotAllocation]) -> list[UUID]:
    return [each.lot for each in allocations if isinstance(each.lot, UUID)]

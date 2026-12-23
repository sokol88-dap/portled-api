"""Matching a draft's items to the owner's records
(docs/import-pipeline.md#ledger-matching).

Only structured fields are compared, exactly. ``facts.item_facts`` reads an item,
``searches`` names the records of the owner's that could concern the items, and
``match`` has the legs joined (``joining.join_legs``), applies the rules to the
records the caller found, and gives each item its candidates and at most one
proposal.
"""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from src.common.decimals import format_decimal
from src.imports.core.facts import (
    CANDIDATES_PER_ITEM,
    NEAR_DAYS,
    RECEIPT_DAYS,
    ItemFacts,
    ReuploadKey,
    days_apart,
    outward,
)
from src.imports.core.joining import Joins, join_legs, possible_leg
from src.ledger.core.movements import BETWEEN_BUCKETS
from src.ledger.core.records import (
    PendingTransfer,
    RecordedLeg,
    RecordedSnapshot,
    SearchedQuantity,
    SourceRef,
)

# The source system of the external IDs statements give. The contract sends none,
# and an account belongs to one institution.
SOURCE_SYSTEM: Final = "statement"

# The kinds that state a movement, not a balance or terms.
_MOVING_KINDS: Final = frozenset({"operation", "unclassified"})


class Rule(StrEnum):
    """Why something is a candidate, in the order the rules apply."""

    REUPLOAD = "reupload"
    EXTERNAL_ID = "external_id"
    PENDING_TRANSFER = "pending_transfer"
    SAME_AMOUNT = "same_amount"
    OTHER_LEG = "other_leg"


_RANK: Final = {rule: rank for rank, rule in enumerate(Rule)}


class TargetKind(StrEnum):
    OPERATION = "operation"
    BALANCE_SNAPSHOT = "balance_snapshot"
    DEPOSIT_TERMS = "deposit_terms"


# The kind of record that an item of each kind can be linked to.
TARGET_KINDS: Final[Mapping[str, TargetKind]] = {
    "operation": TargetKind.OPERATION,
    "unclassified": TargetKind.OPERATION,
    "balance_snapshot": TargetKind.BALANCE_SNAPSHOT,
    "contract_terms": TargetKind.DEPOSIT_TERMS,
}


class Candidate(BaseModel):
    """A record the item may state, or another draft item that may be its other
    leg, as ``draft_items.candidates`` stores it. ``difference`` is what was sent
    less what was received."""

    model_config = ConfigDict(frozen=True)

    rule: Rule
    target_kind: TargetKind | None = None
    target_id: UUID | None = None
    item_id: UUID | None = None
    difference: str | None = None


class ProposedDecision(BaseModel):
    """What ``draft_items.proposed_decision`` stores. With ``with_item_id``, the
    two items are decided, linked and posted as one unit."""

    model_config = ConfigDict(frozen=True)

    decision: Literal["create", "link"]
    target_id: UUID | None = None
    received_on: date | None = None
    expected_revision: int | None = None
    with_item_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class Outcome:
    item_id: UUID
    candidates: tuple[Candidate, ...]
    proposal: ProposedDecision | None


@dataclass(frozen=True, slots=True)
class Target:
    kind: TargetKind
    id: UUID


@dataclass(frozen=True, slots=True)
class Decision:
    """The owner's decision on an item, made at the import's ``revision``. Of a
    joined pair, each item has the same one, and names the other in ``with_seq``."""

    decision: Literal["create", "link", "skip"]
    revision: int
    target: Target | None = None
    with_seq: int | None = None
    reason: str | None = None
    adopt_as_opening: bool = False


# A draft nobody has reviewed yet.
_UNDECIDED: Final[Mapping[int, Decision]] = {}


@dataclass(frozen=True, slots=True)
class Committed:
    """A record committed from the same stored file: the facts of the item it was
    committed from, and the locators of that item's evidence."""

    key: ReuploadKey
    target: Target
    locators: frozenset[str]


@dataclass(frozen=True, slots=True)
class Records:
    """The owner's records that could concern a draft's items. ``legs`` holds every
    current leg of the operations named by an external ID or committed from the
    file, and those of the searched quantities."""

    legs: Sequence[RecordedLeg] = ()
    sources: Sequence[SourceRef] = ()
    pending: Sequence[PendingTransfer] = ()
    snapshots: Sequence[RecordedSnapshot] = ()
    terms_accounts: Mapping[UUID, UUID] = field(default_factory=dict[UUID, UUID])
    committed: Sequence[Committed] = ()


@dataclass(frozen=True, slots=True)
class Searches:
    """What to look for: quantities that moved, balances that stood, receipts of
    pending transfers, and external IDs as (account, ID)."""

    moved: list[SearchedQuantity]
    stood: list[SearchedQuantity]
    receipts: list[SearchedQuantity]
    external_ids: list[tuple[UUID, str]]


def searches(items: Sequence[ItemFacts]) -> Searches:
    moved: dict[tuple[UUID, UUID, Decimal], tuple[date, date]] = {}
    stood: dict[tuple[UUID, UUID, Decimal], tuple[date, date]] = {}
    receipts: dict[tuple[UUID, UUID, Decimal], tuple[date, date]] = {}
    external_ids: dict[tuple[UUID, str], None] = {}
    for item in items:
        if item.account_id is None:
            continue
        if item.kind in _MOVING_KINDS and item.external_id is not None:
            external_ids[item.account_id, item.external_id] = None
        signed, day = item.signed, item.day
        if item.asset_id is None or signed is None or day is None:
            continue
        key = (item.account_id, item.asset_id, signed)
        if item.kind == "balance_snapshot":
            _widen(stood, key, day, -NEAR_DAYS, NEAR_DAYS)
        elif item.kind in _MOVING_KINDS:
            _widen(moved, key, day, -NEAR_DAYS, NEAR_DAYS)
        if item.receives:
            _widen(receipts, key, day, -RECEIPT_DAYS, 0)
    return Searches(
        _searched(moved), _searched(stood), _searched(receipts), list(external_ids)
    )


def _widen(
    ranges: dict[tuple[UUID, UUID, Decimal], tuple[date, date]],
    key: tuple[UUID, UUID, Decimal],
    day: date,
    before: int,
    after: int,
) -> None:
    first, last = _shifted(day, before), _shifted(day, after)
    earlier = ranges.get(key, (first, last))
    ranges[key] = (min(first, earlier[0]), max(last, earlier[1]))


def _shifted(day: date, days: int) -> date:
    """``days`` later, within the calendar."""
    return date.fromordinal(max(1, min(date.max.toordinal(), day.toordinal() + days)))


def _searched(
    ranges: Mapping[tuple[UUID, UUID, Decimal], tuple[date, date]],
) -> list[SearchedQuantity]:
    return [SearchedQuantity(*key, *days) for key, days in ranges.items()]


def match(
    items: Sequence[ItemFacts],
    records: Records,
    decisions: Mapping[int, Decision] = _UNDECIDED,
) -> list[Outcome]:
    """Each item's candidates and proposal. A unit is one item, or two legs joined:
    it is proposed one decision, and one record is linked by one unit.

    ``decisions``, by ``seq``, are facts to the undecided items. A decided link
    holds its record. A pair the owner decided is joined, and an item decided alone
    isn't. A skipped item states nothing to the others."""
    recorded = _Recorded(records)
    skipped = {seq for seq, each in decisions.items() if each.decision == "skip"}
    pairs = {
        seq: each.with_seq
        for seq, each in decisions.items()
        if each.with_seq is not None and seq not in skipped
    }
    unpaired = [item for item in items if item.seq not in pairs]
    joins = _joins([i for i in unpaired if i.seq not in skipped], decisions)
    # The legs a skipped item could still have, in case the owner changes their
    # mind. Read for its own candidates only.
    skipped_joins = _joins(unpaired, decisions) if skipped else joins
    undecided = [item for item in items if item.seq not in decisions]
    stating = Counter((item.reupload_key, item.account_id) for item in undecided)
    found = {
        item.seq: recorded.by_rules(
            item, repeated=stating[item.reupload_key, item.account_id] > 1
        )
        for item in items
    }
    units = _units(items, {**joins.joined, **pairs})
    linked = {
        unit[0].seq: decision.target
        for unit in units
        if (decision := decisions.get(unit[0].seq)) is not None
        and decision.target is not None
    }
    open_units = [unit for unit in units if unit[0].seq not in decisions]
    linked |= _linked(
        open_units, found, joins, recorded, _Rows(undecided), set(linked.values())
    )
    _set_aside_stated(units, linked, found, recorded, decisions)
    linking = {item.seq for unit in units if unit[0].seq in linked for item in unit}
    outcomes: list[Outcome] = []
    for unit in units:
        target = linked.get(unit[0].seq)
        for item in unit:
            found[item.seq] += recorded.near(item, own=target)
        is_skipped = unit[0].seq in skipped
        proposal = None if is_skipped else _proposal(unit, target, found, joins)
        offering = skipped_joins if is_skipped else joins
        for item in unit:
            others = [other for other in unit if other is not item]
            candidates = _candidates(
                item, others, proposal, found[item.seq], offering, linking
            )
            decided = proposal
            if proposal is not None and others:
                decided = proposal.model_copy(
                    update={"with_item_id": others[0].item_id}
                )
            outcomes.append(Outcome(item.item_id, candidates, decided))
    return outcomes


def _joins(items: Sequence[ItemFacts], decisions: Mapping[int, Decision]) -> Joins:
    return join_legs(
        [item for item in items if item.is_leg],
        [item for item in items if item.receives and item.type == "cash_in"],
        alone=decisions.keys(),
    )


# The ledger rules.


@dataclass(frozen=True, slots=True)
class _Found:
    """A record a rule found for an item. A ``proposable`` one may be linked, if
    it is the only one its rule found."""

    rule: Rule
    target: Target
    days: int = 0
    proposable: bool = False
    revision: int | None = None


type _Holding = tuple[UUID | None, UUID, Decimal]


@dataclass(frozen=True, slots=True)
class _FromFile:
    """What was committed of one key at one account, and by the locators of the
    evidence it was committed from."""

    targets: list[Target]
    by_locators: Mapping[frozenset[str], list[Target]]


class _Recorded:
    """The owner's records, indexed by what each rule looks them up by."""

    def __init__(self, records: Records) -> None:
        self._legs: defaultdict[_Holding, list[RecordedLeg]] = defaultdict(list)
        self._operations: defaultdict[UUID, list[RecordedLeg]] = defaultdict(list)
        legs = sorted(
            dict.fromkeys(records.legs),
            key=lambda leg: (leg.effective_on, leg.operation_id),
        )
        for leg in legs:
            self._legs[leg.account_id, leg.asset_id, leg.quantity].append(leg)
            self._operations[leg.operation_id].append(leg)
        self._by_id: dict[tuple[UUID, str], UUID] = {}
        self._ids: defaultdict[tuple[UUID, UUID], set[str]] = defaultdict(set)
        for source in records.sources:
            self._by_id[source.account_id, source.external_id] = source.operation_id
            self._ids[source.operation_id, source.account_id].add(source.external_id)
        self._pending: defaultdict[_Holding, list[PendingTransfer]] = defaultdict(list)
        for transfer in sorted(records.pending, key=_sending):
            receipt = (transfer.to_account_id, transfer.asset_id, transfer.quantity)
            self._pending[receipt].append(transfer)
        self._snapshots: defaultdict[_Holding, list[RecordedSnapshot]] = defaultdict(
            list
        )
        self._observed: dict[UUID, UUID] = {}
        for snapshot in sorted(records.snapshots, key=lambda s: (s.observed_on, s.id)):
            balance = (snapshot.account_id, snapshot.asset_id, snapshot.quantity)
            self._snapshots[balance].append(snapshot)
            self._observed[snapshot.id] = snapshot.account_id
        self._terms = records.terms_accounts
        self._committed: defaultdict[
            ReuploadKey, defaultdict[Target, set[frozenset[str]]]
        ] = defaultdict(lambda: defaultdict(set))
        for committed in records.committed:
            self._committed[committed.key][committed.target].add(committed.locators)
        self._files: dict[tuple[ReuploadKey, UUID | None], _FromFile] = {}
        # What linking units' items state, and whether each states it as a fee.
        self._stated: defaultdict[_Holding, defaultdict[Target, Counter[bool]]] = (
            defaultdict(lambda: defaultdict(Counter))
        )
        self._received: dict[tuple[_Holding, date, UUID | None], list[_Found]] = {}
        self._open: dict[tuple[_Holding, bool], list[RecordedLeg]] = {}
        self._open_balances: dict[_Holding, list[RecordedSnapshot]] = {}

    def by_rules(self, item: ItemFacts, *, repeated: bool) -> list[_Found]:
        """What the rules that may link find, in their order. ``repeated`` says
        that another item states the same facts at the account."""
        if item.account_id is None:
            return []
        return [
            *self._reuploaded(item, repeated=repeated),
            *self._by_external_id(item),
            *self._receipts(item),
        ]

    def _reuploaded(self, item: ItemFacts, *, repeated: bool) -> list[_Found]:
        """Rule 1. Several rows of the same facts, or several records, are told
        apart by their locators: only the row a record was committed from claims
        it. The owner may have edited the kind, then or now, so a record of another
        kind than the item states is only a candidate."""
        committed = self._from_file(item.reupload_key, item.account_id)
        told_apart = committed.targets
        if repeated or len(told_apart) > 1:
            told_apart = committed.by_locators.get(item.locators, [])
        linked = told_apart[0] if len(told_apart) == 1 else None
        shown = committed.targets[:CANDIDATES_PER_ITEM]
        if linked is not None and linked not in shown:
            shown = [linked, *shown]
        return [
            _Found(
                Rule.REUPLOAD,
                target,
                proposable=target == linked and target.kind == TARGET_KINDS[item.kind],
            )
            for target in shown
        ]

    def _from_file(self, key: ReuploadKey, account_id: UUID | None) -> _FromFile:
        """The records of the account committed from items of these facts, read
        once however many items share them."""
        found = self._files.get((key, account_id))
        if found is None:
            committed: Mapping[Target, set[frozenset[str]]] = self._committed.get(
                key, {}
            )
            targets = sorted(
                (target for target in committed if self._is_at(target, account_id)),
                key=lambda target: target.id,
            )
            by_locators: defaultdict[frozenset[str], list[Target]] = defaultdict(list)
            for target in targets:
                for locators in committed[target]:
                    by_locators[locators].append(target)
            found = self._files[key, account_id] = _FromFile(targets, by_locators)
        return found

    def _is_at(self, target: Target, account_id: UUID | None) -> bool:
        """Whether the record still counts and is the account's."""
        match target.kind:
            case TargetKind.OPERATION:
                legs = self._operations.get(target.id, [])
                return any(leg.account_id == account_id for leg in legs)
            case TargetKind.BALANCE_SNAPSHOT:
                return self._observed.get(target.id) == account_id
            case TargetKind.DEPOSIT_TERMS:
                return self._terms.get(target.id) == account_id

    def _by_external_id(self, item: ItemFacts) -> list[_Found]:
        """Rule 2. Banks reuse one ID for a payment and its fee, so only a leg
        that moves the item's own quantity proposes a link."""
        if item.kind not in _MOVING_KINDS or item.external_id is None:
            return []
        assert item.account_id is not None
        operation = self._by_id.get((item.account_id, item.external_id))
        if operation is None or operation not in self._operations:
            return []
        legs = self._operations[operation]
        return [
            _Found(
                Rule.EXTERNAL_ID,
                Target(TargetKind.OPERATION, operation),
                min(days_apart(item.day, leg.effective_on) for leg in legs),
                item.kind == "operation"
                and any(self._moves(item, leg) for leg in legs),
            )
        ]

    def _receipts(self, item: ItemFacts) -> list[_Found]:
        """Rule 3: the pending transfers the item may be the receipt of."""
        day, signed = item.day, item.signed
        if not item.receives or item.asset_id is None or day is None or signed is None:
            return []
        holding = (item.account_id, item.asset_id, signed)
        key = (holding, day, item.counter_id)
        found = self._received.get(key)
        if found is None:
            found = self._received[key] = self._waiting(holding, day, item.counter_id)
        return found

    def _waiting(
        self, holding: _Holding, day: date, sender: UUID | None
    ) -> list[_Found]:
        """The transfers sent in time to arrive on ``day``, the ones sent last
        first when there are many. A receipt that names another of the owner's
        accounts as its sender is only offered a transfer, and that transfer is
        none of those that could be the single one."""
        waiting = self._pending.get(holding, [])
        first = bisect_left(waiting, _shifted(day, -RECEIPT_DAYS), key=_sent_on)
        in_time = waiting[first : bisect_right(waiting, day, key=_sent_on)]
        fitting: list[PendingTransfer] = []
        others: list[PendingTransfer] = []
        for transfer in in_time:
            fits = sender in (None, transfer.from_account_id)
            (fitting if fits else others).append(transfer)
        return [
            _Found(
                Rule.PENDING_TRANSFER,
                Target(TargetKind.OPERATION, transfer.operation_id),
                (day - transfer.sent_on).days,
                proposable=proposable,
                revision=transfer.revision,
            )
            for transfers, proposable in ((fitting, True), (others, False))
            for transfer in transfers[-CANDIDATES_PER_ITEM:]
        ]

    def set_aside(self, item: ItemFacts, target: Target) -> None:
        """``item``, of the unit that links ``target``, states one leg or balance
        of it, which no later ``near`` offers. The record's other legs, such as a
        fee, stay candidates."""
        if (holding := _holding(item)) is not None:
            self._stated[holding][target][item.type == "fee"] += 1

    def enters(self, item: ItemFacts) -> bool:
        """Whether rule 4 finds the item a recorded entry. A pending transfer it
        may receive is none: it has no receiving leg."""
        key, day = _holding(item), item.day
        # A receipt says where, what and when it received.
        assert key is not None
        assert day is not None
        return next(self._moved(item, key, day), None) is not None

    def near(self, item: ItemFacts, *, own: Target | None) -> list[_Found]:
        """Rule 4: the nearest records of the item's quantity, never proposed. What
        a unit's items state of a record it links is left out, and ``own``, the
        record of the item's unit, is kept."""
        key, day = _holding(item), item.day
        if key is None or day is None:
            return []
        if item.kind == "balance_snapshot":
            records = self._standing(key, day)
        elif item.kind in _MOVING_KINDS:
            records = self._moved(item, key, day)
        else:
            return []
        found: dict[Target, _Found] = {}
        if own is not None and (days := self._fitting(item, own)) is not None:
            found[own] = _Found(Rule.SAME_AMOUNT, own, days)
        for target, days in records:
            if len(found) == CANDIDATES_PER_ITEM:
                break
            found.setdefault(target, _Found(Rule.SAME_AMOUNT, target, days))
        return list(found.values())

    def _moved(
        self, item: ItemFacts, key: _Holding, day: date
    ) -> Iterator[tuple[Target, int]]:
        """An item with an external ID is compared only with records that have
        none at the account, and with itemised fees: the record that has its ID is
        rule 2's, and another ID tells two genuine entries of one day apart. A fee
        a larger operation itemises has no entry of its own for that ID to be of."""
        legs = self._open_legs(key, unnamed=item.external_id is not None)
        for leg in outward(legs, _leg_day, day.toordinal()):
            days = days_apart(day, leg.effective_on)
            if days > NEAR_DAYS:
                return
            if self._moves(item, leg):
                yield Target(TargetKind.OPERATION, leg.operation_id), days

    def _open_legs(self, key: _Holding, *, unnamed: bool) -> list[RecordedLeg]:
        """The legs of a holding that no linking unit states, filtered once however
        many items look for them."""
        found = self._open.get((key, unnamed))
        if found is None:
            legs = self._legs.get(key, [])
            stated = self._stated_of(key, legs)
            found = self._open[key, unnamed] = [
                leg
                for index, leg in enumerate(legs)
                if index not in stated
                and not (
                    unnamed
                    and (leg.operation_id, leg.account_id) in self._ids
                    and not _is_itemised_fee(leg)
                )
            ]
        return found

    def _stated_of(self, key: _Holding, legs: Sequence[RecordedLeg]) -> set[int]:
        """Which of the holding's legs linking units state: for each item one leg
        of its record, a fee for a fee row and another leg for another row, or, if
        there is none of that sort, whichever is left."""
        of_records: Mapping[Target, Counter[bool]] = self._stated.get(key, {})
        waiting = {target: Counter(rows) for target, rows in of_records.items()}
        stated: set[int] = set()
        for own_sort in (True, False):
            for index, leg in enumerate(legs):
                rows = waiting.get(Target(TargetKind.OPERATION, leg.operation_id))
                if rows is None or index in stated:
                    continue
                fee_row = (leg.role == "fee") is own_sort
                if rows[fee_row]:
                    rows[fee_row] -= 1
                    stated.add(index)
        return stated

    def _standing(self, key: _Holding, day: date) -> Iterator[tuple[Target, int]]:
        snapshots = self._open_snapshots(key)
        for snapshot in outward(snapshots, _snapshot_day, day.toordinal()):
            days = days_apart(day, snapshot.observed_on)
            if days > NEAR_DAYS:
                return
            yield Target(TargetKind.BALANCE_SNAPSHOT, snapshot.id), days

    def _open_snapshots(self, key: _Holding) -> list[RecordedSnapshot]:
        found = self._open_balances.get(key)
        if found is None:
            stated: Mapping[Target, Counter[bool]] = self._stated.get(key, {})
            found = self._open_balances[key] = [
                snapshot
                for snapshot in self._snapshots.get(key, [])
                if Target(TargetKind.BALANCE_SNAPSHOT, snapshot.id) not in stated
            ]
        return found

    def fits_outside(
        self, item: ItemFacts, target: Target, unit: _Unit, rows: _Rows
    ) -> bool:
        """Whether a row outside ``unit`` could be the leg of ``target`` that
        ``item`` fits."""
        holding = _holding(item)
        # It fits a leg, so it says where and what it moved.
        assert holding is not None
        assert item.account_id is not None
        members = {each.seq for each in unit}
        for leg in self._operations.get(target.id, []):
            if not self._may_be(item, leg):
                continue
            if days_apart(item.day, leg.effective_on) > NEAR_DAYS:
                continue
            ids = self._ids.get((leg.operation_id, item.account_id), set[str]())
            day = leg.effective_on.toordinal()
            for near in range(day - NEAR_DAYS, day + NEAR_DAYS + 1):
                if any(row.seq not in members for row in rows.on(holding, near, ids)):
                    return True
        return False

    def states(self, item: ItemFacts, target: Target) -> bool:
        """Whether the item's own facts fit the record its other leg links."""
        return self._fitting(item, target) is not None

    def _fitting(self, item: ItemFacts, target: Target) -> int | None:
        """How many days from the item the operation moved the item's quantity, or
        the snapshot observed it, if it did nearby."""
        holding = _holding(item)
        if target.kind == TargetKind.BALANCE_SNAPSHOT and holding is not None:
            days = [
                snapshot.observed_on
                for snapshot in self._snapshots.get(holding, [])
                if snapshot.id == target.id
            ]
        else:
            days = [
                leg.effective_on
                for leg in self._operations.get(target.id, [])
                if self._may_be(item, leg)
            ]
        nearest = min((days_apart(item.day, day) for day in days), default=None)
        return None if nearest is None or nearest > NEAR_DAYS else nearest

    def _may_be(self, item: ItemFacts, leg: RecordedLeg) -> bool:
        """The leg moves the item's quantity, and no other external ID tells the two
        apart: two genuine entries of one day stay separate."""
        if not self._moves(item, leg):
            return False
        assert item.account_id is not None
        ids = self._ids.get((leg.operation_id, item.account_id))
        return item.external_id is None or not ids or item.external_id in ids

    def _moves(self, item: ItemFacts, leg: RecordedLeg) -> bool:
        if item.role is None and leg.role in BETWEEN_BUCKETS:
            return False
        moved = (leg.account_id, leg.asset_id, leg.quantity)
        return _holding(item) == moved and item.role in (None, leg.role)


def _holding(item: ItemFacts) -> _Holding | None:
    """What the item states moved, or stood, and where, if it says. An unmapped
    item has none, so it matches no leg: a transit leg has no account either."""
    signed = item.signed
    if item.account_id is None or item.asset_id is None or signed is None:
        return None
    return item.account_id, item.asset_id, signed


class _Rows:
    """The items that state a movement, by what and when, so that a few lookups
    tell whether one outside a unit fits a record too."""

    def __init__(self, items: Sequence[ItemFacts]) -> None:
        self._on: defaultdict[tuple[_Holding, int], list[ItemFacts]] = defaultdict(list)
        self._named: defaultdict[tuple[_Holding, int, str | None], list[ItemFacts]] = (
            defaultdict(list)
        )
        for item in items:
            holding = _holding(item)
            if holding is None or item.day is None:
                continue
            if item.kind in _MOVING_KINDS and item.role is None:
                day = item.day.toordinal()
                self._on[holding, day].append(item)
                self._named[holding, day, item.external_id].append(item)

    def on(self, holding: _Holding, day: int, ids: set[str]) -> Iterator[ItemFacts]:
        """Some of the rows of ``day`` that state ``holding`` and that a record
        with ``ids`` at the account could be. A unit has one item of a holding at
        most, so two show one outside it."""
        if not ids:
            yield from self._on.get((holding, day), [])[:2]
            return
        for external_id in (None, *ids):
            yield from self._named.get((holding, day, external_id), [])[:2]


def _sending(transfer: PendingTransfer) -> tuple[date, UUID]:
    return transfer.sent_on, transfer.operation_id


def _sent_on(transfer: PendingTransfer) -> date:
    return transfer.sent_on


def _is_itemised_fee(leg: RecordedLeg) -> bool:
    return leg.role == "fee" and leg.operation_type != "fee"


def _leg_day(leg: RecordedLeg) -> int:
    return leg.effective_on.toordinal()


def _snapshot_day(snapshot: RecordedSnapshot) -> int:
    return snapshot.observed_on.toordinal()


# Units and their proposals.

type _Unit = tuple[ItemFacts, ...]


def _units(items: Sequence[ItemFacts], joined: Mapping[int, int]) -> list[_Unit]:
    by_seq = {item.seq: item for item in items}
    units: list[_Unit] = []
    for item in items:
        other = joined.get(item.seq)
        if other is None:
            units.append((item,))
        elif other > item.seq:
            units.append((item, by_seq[other]))
    return units


def _claim(found: Sequence[_Found]) -> Target | None:
    """The record the first rule that found anything links, if it is the only one."""
    if not found:
        return None
    proposable = [
        each.target for each in found if each.rule == found[0].rule and each.proposable
    ]
    return proposable[0] if len(proposable) == 1 else None


def _linked(
    units: Sequence[_Unit],
    found: Mapping[int, list[_Found]],
    joins: Joins,
    recorded: _Recorded,
    rows: _Rows,
    held: Collection[Target],
) -> dict[int, Target]:
    """The record each unit links, by the ``seq`` of its first item. A record two
    units claim is linked by neither, and one that the owner linked, ``held``, by no
    other."""
    claims = [{_claim(found[item.seq]) for item in unit} - {None} for unit in units]
    claimants = Counter(target for claimed in claims for target in claimed)
    linked: dict[int, Target] = {}
    for unit, claimed in zip(units, claims, strict=True):
        if len(claimed) != 1:
            continue
        [target] = claimed
        assert target is not None
        if claimants[target] != 1 or target in held:
            continue
        alone = len(unit) == 1
        # An exchange takes both its legs, and a leg that may have another isn't
        # decided alone.
        if alone and (unit[0].type == "fx" or unit[0].seq in joins.possible):
            continue
        if not all(_allows(item, target, found[item.seq], recorded) for item in unit):
            continue
        # A leg that only fits the record may not be the row that states it.
        if any(
            not _proposes(found[item.seq], target)
            and recorded.fits_outside(item, target, unit, rows)
            for item in unit
        ):
            continue
        linked[unit[0].seq] = target
    return linked


def _set_aside_stated(
    units: Sequence[_Unit],
    linked: dict[int, Target],
    found: Mapping[int, list[_Found]],
    recorded: _Recorded,
    decisions: Mapping[int, Decision],
) -> None:
    """Set aside what the units of rules 1 and 2, and the owner's links, state.
    Then take out of ``linked`` each receipt that only rule 3 links while a recorded
    entry states its row too: that is a second possible match.

    A link of rule 3 alone has nothing to set aside, so the order of the units
    doesn't matter: its receipt is not recorded, and a row that could be its
    sending leg keeps a pair from linking (``_Recorded.fits_outside``)."""
    receipts: list[_Unit] = []
    for unit in units:
        target = linked.get(unit[0].seq)
        if target is None:
            continue
        if unit[0].seq not in decisions and _only_received(unit, target, found):
            receipts.append(unit)
        else:
            for item in unit:
                recorded.set_aside(item, target)
    for unit in receipts:
        if any(item.receives and recorded.enters(item) for item in unit):
            del linked[unit[0].seq]


def _only_received(
    unit: _Unit, target: Target, found: Mapping[int, list[_Found]]
) -> bool:
    """Whether rule 3 alone claims the record for the unit."""
    return all(
        found[item.seq][0].rule == Rule.PENDING_TRANSFER
        for item in unit
        if _claim(found[item.seq]) == target
    )


def _proposes(found: Sequence[_Found], target: Target) -> bool:
    """Whether a rule would link the record for the item it found this for."""
    return any(each.target == target and each.proposable for each in found)


def _allows(
    item: ItemFacts, target: Target, found: Sequence[_Found], recorded: _Recorded
) -> bool:
    """Whether the item lets its unit link ``target``: the first rule that found
    anything for it, if one did, found that record too, and either proposes it or
    the item's own facts fit it."""
    first = [each for each in found if each.rule == found[0].rule]
    if first and all(each.target != target for each in first):
        return False
    return _proposes(first, target) or recorded.states(item, target)


def _proposal(
    unit: _Unit,
    target: Target | None,
    found: Mapping[int, list[_Found]],
    joins: Joins,
) -> ProposedDecision | None:
    """A link to the unit's record, or ``create`` when nothing could be it and the
    unit can be posted. A pair's decision doesn't name the partner yet."""
    if target is not None:
        for item in unit:
            for each in found[item.seq]:
                if each.rule == Rule.PENDING_TRANSFER and each.target == target:
                    return ProposedDecision(
                        decision="link",
                        target_id=target.id,
                        received_on=item.day,
                        expected_revision=each.revision,
                    )
        return ProposedDecision(decision="link", target_id=target.id)
    if any(
        found[item.seq]
        or item.seq in joins.possible
        or item.seq in joins.receipts
        or not item.postable
        for item in unit
    ):
        return None
    if len(unit) == 1 and not _posts_alone(unit[0]):
        return None
    return ProposedDecision(decision="create")


def _posts_alone(item: ItemFacts) -> bool:
    """An exchange takes two legs. A transfer alone is one that was sent to another
    of the owner's accounts: the receipt alone doesn't say when it was sent."""
    if item.needs_other_leg:
        return False
    if item.type != "transfer":
        return True
    return (
        item.direction == "out"
        and item.account_id is not None
        and item.counter_id is not None
        and item.counter_id != item.account_id
    )


def _candidates(
    item: ItemFacts,
    partners: Sequence[ItemFacts],
    proposal: ProposedDecision | None,
    found: Sequence[_Found],
    joins: Joins,
    linking: set[int],
) -> tuple[Candidate, ...]:
    """Each record once, by its earliest rule, and, without a proposal, the legs
    that could be the item's other one. A row on the other side of a transfer
    that links a record is explained by it, so it is listed only where nothing
    else says why the item has no proposal."""
    # The rules found in their order, so a record's first is its earliest.
    best: dict[Target, _Found] = {}
    for each in found:
        best.setdefault(each.target, each)
    proposed = None if proposal is None else proposal.target_id
    ranked = [
        (
            _RANK[each.rule],
            each.target.id != proposed,
            each.days,
            each.target.id.int,
            Candidate(
                rule=each.rule,
                target_kind=each.target.kind,
                target_id=each.target.id,
            ),
        )
        for each in best.values()
    ]
    if proposal is None:
        possible = [possible_leg(item, partner) for partner in partners]
        possible += joins.possible.get(item.seq, [])
        sides = joins.receipts.get(item.seq, [])
        possible += [each for each in sides if each.seq not in linking]
        if not best and not possible:
            possible = sides
        ranked += [
            (
                _RANK[Rule.OTHER_LEG],
                True,
                each.days,
                each.seq,
                Candidate(
                    rule=Rule.OTHER_LEG,
                    item_id=each.item_id,
                    difference=None
                    if each.difference is None
                    else format_decimal(each.difference),
                ),
            )
            for each in possible
        ]
    ranked.sort(key=lambda entry: entry[:4])
    return tuple(candidate for *_, candidate in ranked[:CANDIDATES_PER_ITEM])

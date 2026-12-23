"""Joining a draft's legs (docs/import-pipeline.md#joining-two-legs): which two
items the document proves to be one transfer or exchange, and which others may be.
Only structured fields are compared."""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import (
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, localcontext
from itertools import islice
from operator import itemgetter
from uuid import UUID

from src.common.decimals import LEDGER_CONTEXT
from src.imports.core.facts import (
    CANDIDATES_PER_ITEM,
    NEAR_DAYS,
    RECEIPT_DAYS,
    ItemFacts,
    days_apart,
    outward,
)


@dataclass(frozen=True, slots=True)
class Possible:
    """A leg that may be the other one, and isn't joined to it."""

    item_id: UUID
    seq: int
    days: int
    difference: Decimal | None


@dataclass(frozen=True, slots=True)
class Joins:
    """``joined`` names each joined leg's partner, by ``seq``, both ways.
    ``possible`` holds an unjoined leg's possible other legs, and ``receipts``, for
    a sending and a ``cash_in``, the other side of what may be one transfer."""

    joined: dict[int, int]
    possible: dict[int, list[Possible]]
    receipts: dict[int, list[Possible]]


type _Legs = tuple[list[ItemFacts], list[ItemFacts]]


def join_legs(
    legs: Sequence[ItemFacts],
    cash_ins: Sequence[ItemFacts],
    alone: Collection[int] = (),
) -> Joins:
    """Legs are joined only where the document proves it, in this order: one
    reference, one row, and, for transfers, naming each other's accounts. A leg the
    owner decided ``alone``, by ``seq``, is joined to none."""
    joined: dict[int, int] = {}
    referred = _join_by_reference(legs, joined)
    _join_by_row(legs, joined, referred)
    for seq in alone:
        if (other := joined.pop(seq, None)) is not None:
            del joined[other]
    by_seq = {leg.seq: leg for leg in legs}
    unjoined = _Unjoined([leg for leg in legs if leg.seq not in joined])
    plausible = {leg.seq: unjoined.partners(leg) for leg in unjoined.legs}
    for leg in unjoined.legs:
        if leg.type != "transfer" or leg.direction != "out":
            continue
        if len(plausible[leg.seq]) != 1:
            continue
        [other] = plausible[leg.seq]
        receipt = by_seq[other]
        if leg.seq in alone or other in alone:
            continue
        if len(plausible[other]) == 1 and _name_each_other(leg, receipt):
            _pair(joined, leg, receipt)
    possible = {
        seq: _ranked(by_seq[seq], others, by_seq)
        for seq, others in plausible.items()
        if others and seq not in joined
    }
    sending = [
        leg
        for leg in legs
        if leg.type == "transfer" and leg.direction == "out" and leg.seq not in joined
    ]
    return Joins(joined, possible, _cash_receipts(sending, cash_ins))


def _cash_receipts(
    sending: Sequence[ItemFacts], cash_ins: Sequence[ItemFacts]
) -> dict[int, list[Possible]]:
    """A document may call the receipt of its transfer a ``cash_in``. A join takes
    one type, so the two are never joined, but each may be the other side of one
    movement. So each is read as the other's possible leg, where something ties
    them, by the rules two transfer legs are."""
    receipts = [replace(item, type="transfer") for item in cash_ins]
    index = _Unjoined([*sending, *receipts], tied=True)
    by_seq = {leg.seq: leg for leg in index.legs}
    partners = {leg.seq: index.partners(leg) for leg in index.legs}
    return {
        seq: _ranked(by_seq[seq], others, by_seq)
        for seq, others in partners.items()
        if others
    }


def _ranked(
    leg: ItemFacts, others: Iterable[int], by_seq: Mapping[int, ItemFacts]
) -> list[Possible]:
    """``others`` as candidates of ``leg``, the nearest first."""
    return sorted(
        (possible_leg(leg, by_seq[other]) for other in others),
        key=lambda found: (found.days, found.seq),
    )


def _shared(
    legs: Sequence[ItemFacts], keys: Callable[[ItemFacts], Iterable[str]]
) -> Iterable[_Legs]:
    """The outgoing and the incoming legs of one type that share a key."""
    groups: defaultdict[tuple[str | None, str], _Legs] = defaultdict(lambda: ([], []))
    for leg in legs:
        for key in keys(leg):
            outgoing, incoming = groups[leg.type, key]
            (outgoing if leg.direction == "out" else incoming).append(leg)
    return groups.values()


def _references(leg: ItemFacts) -> tuple[str, ...]:
    return () if leg.external_id is None else (leg.external_id,)


def _join_by_reference(legs: Sequence[ItemFacts], joined: dict[int, int]) -> set[int]:
    """Returns the legs whose reference an opposite leg has, joined or not: no
    weaker evidence joins them to another."""
    referred: set[int] = set()
    for outgoing, incoming in _shared(legs, _references):
        if not (outgoing and incoming):
            continue
        referred.update(leg.seq for leg in (*outgoing, *incoming))
        if len(outgoing) == len(incoming) == 1 and _agree(outgoing[0], incoming[0]):
            _pair(joined, outgoing[0], incoming[0])
    return referred


def _join_by_row(
    legs: Sequence[ItemFacts], joined: dict[int, int], referred: set[int]
) -> None:
    """A row that one leg of each direction cites shows both. A leg that shares
    rows with more than one other is joined to none."""
    sharing: defaultdict[int, set[int]] = defaultdict(set)
    crowded: set[int] = set()
    for outgoing, incoming in _shared(legs, lambda leg: leg.rows):
        if not (outgoing and incoming):
            continue
        if len(outgoing) == len(incoming) == 1:
            sharing[outgoing[0].seq].add(incoming[0].seq)
            sharing[incoming[0].seq].add(outgoing[0].seq)
        else:
            crowded.update(leg.seq for leg in (*outgoing, *incoming))
    by_seq = {leg.seq: leg for leg in legs}
    for seq, others in sharing.items():
        leg = by_seq[seq]
        if leg.direction != "out" or len(others) != 1:
            continue
        [other] = others
        ambiguous = len(sharing[other]) != 1 or seq in crowded or other in crowded
        unavailable = seq in referred or other in referred
        if not ambiguous and not unavailable and _agree(leg, by_seq[other]):
            _pair(joined, leg, by_seq[other])


def _pair(joined: dict[int, int], outgoing: ItemFacts, incoming: ItemFacts) -> None:
    joined[outgoing.seq] = incoming.seq
    joined[incoming.seq] = outgoing.seq


def _agree(outgoing: ItemFacts, incoming: ItemFacts) -> bool:
    """What any two joined legs must agree on: an exchange has two assets, and a
    transfer one asset and amount, two accounts, and no receipt before its
    sending."""
    if outgoing.type == "fx":
        assets = (outgoing.asset, incoming.asset)
        return None not in assets and outgoing.asset != incoming.asset
    return (
        _between_two_accounts(outgoing, incoming)
        and outgoing.quantity is not None
        and outgoing.quantity == incoming.quantity
    )


def _between_two_accounts(outgoing: ItemFacts, incoming: ItemFacts) -> bool:
    """One asset from one account to another, and no receipt before its sending."""
    return (
        None not in (outgoing.account, incoming.account)
        and outgoing.account != incoming.account
        and outgoing.asset is not None
        and outgoing.asset == incoming.asset
        and outgoing.day is not None
        and incoming.day is not None
        and outgoing.day <= incoming.day
    )


def may_join(first: ItemFacts, second: ItemFacts) -> bool:
    """Whether the owner may join two legs: one is the other's possible leg, by the
    rules that offer it as a candidate, and one operation could post them. So legs
    that share a reference or a row must still be two sides of one movement."""
    if not (first.is_leg and second.is_leg) or first.type != second.type:
        return False
    if first.direction == second.direction:
        return False
    outgoing, incoming = (
        (first, second) if first.direction == "out" else (second, first)
    )
    tied = _shares_a_reference_or_row(outgoing, incoming)
    if outgoing.type == "fx":
        assets = (outgoing.asset, incoming.asset)
        return (
            None not in assets
            and outgoing.asset != incoming.asset
            and (tied or _are_near(outgoing, incoming, NEAR_DAYS))
        )
    if not _delivers(outgoing, incoming):
        return False
    if tied:
        return True
    name_each_other = (outgoing.counter, incoming.counter) == (
        incoming.account,
        outgoing.account,
    )
    return _are_near(outgoing, incoming, RECEIPT_DAYS) and (
        outgoing.quantity == incoming.quantity or name_each_other
    )


def _shares_a_reference_or_row(first: ItemFacts, second: ItemFacts) -> bool:
    if first.external_id is not None and first.external_id == second.external_id:
        return True
    return not set(first.rows).isdisjoint(second.rows)


def _are_near(outgoing: ItemFacts, incoming: ItemFacts, days: int) -> bool:
    return (
        _name_no_third(outgoing, incoming)
        and days_apart(outgoing.day, incoming.day) <= days
    )


def _name_no_third(outgoing: ItemFacts, incoming: ItemFacts) -> bool:
    return outgoing.counter in (None, incoming.account) and incoming.counter in (
        None,
        outgoing.account,
    )


def _delivers(sent: ItemFacts, received: ItemFacts) -> bool:
    """One asset between two accounts, no more of it received than sent."""
    return (
        _between_two_accounts(sent, received)
        and sent.quantity is not None
        and received.quantity is not None
        and received.quantity <= sent.quantity
    )


def _may_receive(sent: ItemFacts, received: ItemFacts) -> bool:
    """Whether a shared reference or row may tie a sending and a ``cash_in``: the
    limits that legs naming each other's accounts keep, with less received than
    sent allowed. ``_sharing_tied`` reads no row more than ``RECEIPT_DAYS``
    away."""
    return _name_no_third(sent, received) and _delivers(sent, received)


def _name_each_other(outgoing: ItemFacts, incoming: ItemFacts) -> bool:
    return (
        _agree(outgoing, incoming)
        and outgoing.counter == incoming.account
        and incoming.counter == outgoing.account
        and days_apart(outgoing.day, incoming.day) <= RECEIPT_DAYS
    )


def possible_leg(leg: ItemFacts, other: ItemFacts) -> Possible:
    """``other`` as a candidate of ``leg``, with what was taken on the way if a
    transfer's amounts differ."""
    outgoing, incoming = (leg, other) if leg.direction == "out" else (other, leg)
    difference = None
    if (
        leg.type == "transfer"
        and leg.asset is not None
        and leg.asset == other.asset
        and outgoing.quantity is not None
        and incoming.quantity is not None
        and outgoing.quantity != incoming.quantity
    ):
        with localcontext(LEDGER_CONTEXT):
            difference = outgoing.quantity - incoming.quantity
    return Possible(
        other.item_id, other.seq, days_apart(leg.day, other.day), difference
    )


def _opposite(direction: str | None) -> str:
    return "in" if direction == "out" else "out"


def _ordinal_of(day: date | None) -> int:
    return 0 if day is None else day.toordinal()


type _SharedKey = tuple[str, str | None, str, str]

# What _may_receive reads of a row besides its day: account, counter account,
# asset and quantity.
type _Alike = tuple[str | None, str | None, str | None, Decimal | None]

# Asset, account, counter account, day and direction.
type _TransferKey = tuple[str, str, str | None, int, str]

# Asset, counter account, day, direction and quantity.
type _AmountKey = tuple[str, str | None, int, str, Decimal]

# Day, direction and counter account, and for the legs of one account, it too.
type _ExchangeKey = tuple[int, str, str | None]

type _ExchangeAtKey = tuple[int, str, str | None, str | None]

type _ByAsset = defaultdict[str, list[int]]


class _Unjoined:
    """The legs no evidence has joined, indexed so that a leg finds the nearest
    legs that could be its other one without reading them all."""

    def __init__(self, legs: Sequence[ItemFacts], *, tied: bool = False) -> None:
        """With ``tied``, a leg's partners are only those that something ties to
        it: a shared reference or row within ``_may_receive``, or an account one of
        the two names."""
        self.legs = legs
        self._tied = tied
        self._by_seq = {leg.seq: leg for leg in legs}
        self._shared: defaultdict[_SharedKey, list[tuple[int, int]]] = defaultdict(list)
        # With ``tied``, by day too: each group is judged once, however many rows
        # it has.
        self._alike: defaultdict[
            tuple[_SharedKey, int], defaultdict[_Alike, list[int]]
        ] = defaultdict(lambda: defaultdict(list))
        self._transfers: defaultdict[_TransferKey, list[tuple[Decimal, int]]] = (
            defaultdict(list)
        )
        self._amounts: defaultdict[_AmountKey, defaultdict[str, list[int]]] = (
            defaultdict(lambda: defaultdict(list))
        )
        self._exchanges: defaultdict[_ExchangeKey, _ByAsset] = defaultdict(
            lambda: defaultdict(list)
        )
        self._exchanges_at: defaultdict[_ExchangeAtKey, _ByAsset] = defaultdict(
            lambda: defaultdict(list)
        )
        for leg in legs:
            self._add(leg)
        for shared in self._shared.values():
            shared.sort()
        for transfers in self._transfers.values():
            transfers.sort()
        for groups in self._alike.values():
            for seqs in groups.values():
                seqs.sort()

    def _add(self, leg: ItemFacts) -> None:
        direction = leg.direction or ""
        for key in self._shared_keys(leg):
            if self._tied:
                alike = (leg.account, leg.counter, leg.asset, leg.quantity)
                slot = ((*key, direction), _ordinal_of(leg.day))
                self._alike[slot][alike].append(leg.seq)
            else:
                self._shared[*key, direction].append((_ordinal_of(leg.day), leg.seq))
        if leg.asset is None or leg.day is None:
            return
        day = leg.day.toordinal()
        if leg.type == "fx":
            self._exchanges[day, direction, leg.counter][leg.asset].append(leg.seq)
            at = (day, direction, leg.account, leg.counter)
            self._exchanges_at[at][leg.asset].append(leg.seq)
        elif leg.account is not None and leg.quantity is not None:
            transfer = (leg.asset, leg.account, leg.counter, day, direction)
            self._transfers[transfer].append((leg.quantity, leg.seq))
            amount = (leg.asset, leg.counter, day, direction, leg.quantity)
            self._amounts[amount][leg.account].append(leg.seq)

    def _shared_keys(self, leg: ItemFacts) -> Iterator[tuple[str, str | None, str]]:
        for reference in _references(leg):
            yield ("reference", leg.type, reference)
        for row in leg.rows:
            yield ("row", leg.type, row)

    def partners(self, leg: ItemFacts) -> set[int]:
        """The legs that could be ``leg``'s other one: all of them when there are
        few, and otherwise the nearest."""
        near = self._transferring if leg.type == "transfer" else self._exchanging
        sharing = self._sharing_tied if self._tied else self._sharing
        return {*sharing(leg), *near(leg)}

    def _sharing(self, leg: ItemFacts) -> Iterator[int]:
        for key in self._shared_keys(leg):
            entries = self._shared.get((*key, _opposite(leg.direction)), [])
            nearest = outward(entries, itemgetter(0), _ordinal_of(leg.day))
            for _, seq in islice(nearest, CANDIDATES_PER_ITEM):
                yield seq

    def _sharing_tied(self, leg: ItemFacts) -> Iterator[int]:
        """Those of ``_sharing`` that may tie, in its order, reading only the days
        a receipt may be apart and one row of each group that can't be."""
        day = _ordinal_of(leg.day)
        for key in self._shared_keys(leg):
            left = CANDIDATES_PER_ITEM
            for distance in range(RECEIPT_DAYS + 1):
                for near in dict.fromkeys((day - distance, day + distance)):
                    slot = ((*key, _opposite(leg.direction)), near)
                    groups: Mapping[_Alike, list[int]] = self._alike.get(slot, {})
                    seqs = [
                        seq
                        for group in groups.values()
                        if self._allows(leg, group[0])
                        for seq in (
                            group[-CANDIDATES_PER_ITEM:]
                            if near < day
                            else group[:CANDIDATES_PER_ITEM]
                        )
                    ]
                    # Before the leg's day, the last listed come first.
                    seqs.sort(reverse=near < day)
                    yield from seqs[:left]
                    left -= min(left, len(seqs))

    def _allows(self, leg: ItemFacts, other: int) -> bool:
        partner = self._by_seq[other]
        if leg.direction == "out":
            return _may_receive(leg, partner)
        return _may_receive(partner, leg)

    def _transferring(self, leg: ItemFacts) -> Iterator[int]:
        """The same asset between two accounts that nothing contradicts, received
        in time: the same amount, or less between legs that name each other."""
        if None in (leg.account, leg.asset, leg.quantity, leg.day):
            return
        assert leg.day is not None
        near = self._from_anyone if leg.counter is None else self._from_the_named
        step = 1 if leg.direction == "out" else -1
        found = 0
        for distance in range(RECEIPT_DAYS + 1):
            day = leg.day.toordinal() + step * distance
            for counter in (None, leg.account):
                # Tied legs name each other's account on one side at least.
                if self._tied and leg.counter is None and counter is None:
                    continue
                seqs = near(leg, counter, day)
                found += len(seqs)
                yield from seqs
            if found >= CANDIDATES_PER_ITEM:
                return

    def _from_anyone(self, leg: ItemFacts, counter: str | None, day: int) -> list[int]:
        """For a leg that names no counter account: legs of any other account
        that name ``counter``. Each account adds at least one, so it reads few."""
        assert leg.asset is not None
        assert leg.quantity is not None
        key = (leg.asset, counter, day, _opposite(leg.direction), leg.quantity)
        groups: Mapping[str, list[int]] = self._amounts.get(key, {})
        found: list[int] = []
        for account, seqs in groups.items():
            if account != leg.account:
                found += seqs[:CANDIDATES_PER_ITEM]
                if len(found) >= CANDIDATES_PER_ITEM:
                    break
        return found

    def _from_the_named(
        self, leg: ItemFacts, counter: str | None, day: int
    ) -> list[int]:
        """For a leg that names its counter account: that account's legs."""
        assert leg.asset is not None
        assert leg.quantity is not None
        assert leg.counter is not None
        if leg.counter == leg.account:
            return []
        other = _opposite(leg.direction)
        key = (leg.asset, leg.counter, counter, day, other)
        entries = self._transfers.get(key, [])
        first = bisect_left(entries, leg.quantity, key=itemgetter(0))
        last = bisect_right(entries, leg.quantity, key=itemgetter(0))
        matching = entries[first : min(last, first + CANDIDATES_PER_ITEM)]
        if counter == leg.account:
            matching += (
                entries[max(0, first - CANDIDATES_PER_ITEM) : first]
                if leg.direction == "out"
                else entries[last : last + CANDIDATES_PER_ITEM]
            )
        return [seq for _, seq in matching]

    def _exchanging(self, leg: ItemFacts) -> Iterator[int]:
        """Another asset the other way, within a few days."""
        if leg.asset is None or leg.day is None:
            return
        other = _opposite(leg.direction)
        found = 0
        for distance in range(NEAR_DAYS + 1):
            for offset in dict.fromkeys((-distance, distance)):
                day = leg.day.toordinal() + offset
                for counter in dict.fromkeys((None, leg.account)):
                    by_asset: Mapping[str, list[int]] = (
                        self._exchanges.get((day, other, counter), {})
                        if leg.counter is None
                        else self._exchanges_at.get(
                            (day, other, leg.counter, counter), {}
                        )
                    )
                    for asset, seqs in by_asset.items():
                        if asset != leg.asset:
                            yield from seqs[:CANDIDATES_PER_ITEM]
                            found += min(len(seqs), CANDIDATES_PER_ITEM)
                            if found >= CANDIDATES_PER_ITEM:
                                break
            if found >= CANDIDATES_PER_ITEM:
                return

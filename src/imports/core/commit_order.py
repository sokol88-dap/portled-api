"""The order an import's records are posted in (docs/import-pipeline.md#posting-order).

The ledger names the lots of a draw as it is posted, from what its holding has by
then, and at the end of the batch asks whether they were the only ones it could be.
So a draw goes after every leg of the batch that its lots may come from, whichever way
the statement lists its rows. Everything else keeps the order of the days.
"""

from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Sequence
from datetime import date
from enum import IntEnum
from heapq import heappop, heappush
from uuid import UUID

from src.imports.core.commit import Posting
from src.ledger.core.commands import RecordSnapshot
from src.ledger.core.invariants import HoldingKey
from src.ledger.core.movements import BETWEEN_BUCKETS


class _Part(IntEnum):
    """A day's credits, then its draws, which count them, then an opening adopted at
    its end, which counts both."""

    CREDITS = 0
    DRAWS = 1
    OPENING = 2


type _Layer = tuple[date, _Part]


def in_order(
    postings: Iterable[Posting],
    fiat: Collection[UUID],
    unexplained: Collection[HoldingKey],
) -> list[Posting]:
    """By day. Within one, balances go first, then what brings units, then what
    takes them, then as the document lists them. A draw waits for what its lots may
    come from. ``fiat`` holds the assets that are cash, which is in no lot.

    The adopted openings of the ``unexplained`` holdings go before everything: the
    units they hold and no leg says may have been there before any draw. Any other
    adopted opening of units goes after its day's records, which its legs are among.

    Postings that wait for each other, such as units sent there and back in a day,
    have no order that suits them all. The first of them by day goes first.
    """

    def by_day(each: Posting) -> tuple[bool, date, bool, int, int]:
        opened = _opened(each, fiat)
        first = opened in unexplained
        return not first, each.on, opened is not None, each.rank, each.seq

    listed = sorted(postings, key=by_day)
    waiting = _Waiting(listed, fiat, unexplained)
    return [listed[place] for place in waiting.places()]


class _Waiting:
    """Which postings, by their place in the order of the days, wait for which.

    A draw waits for every earlier layer of its holding. A long history has many of
    both, so each layer ends in a gate that waits for the layer and for the gate
    before it, and a draw waits for one gate. The gates are numbered after the
    postings.
    """

    def __init__(
        self,
        listed: Sequence[Posting],
        fiat: Collection[UUID],
        unexplained: Collection[HoldingKey],
    ) -> None:
        self._postings = len(listed)
        self._waits_for: list[list[int]] = [[] for _ in listed]
        layers: defaultdict[HoldingKey, defaultdict[_Layer, list[int]]] = defaultdict(
            lambda: defaultdict(list)
        )
        for place, posting in enumerate(listed):
            for holding, layer in _layers(posting, fiat, unexplained):
                layers[holding][layer].append(place)
        for of_holding in layers.values():
            gate: int | None = None
            for (_, part), places in sorted(of_holding.items()):
                if gate is not None and part != _Part.CREDITS:
                    for place in places:
                        self._waits_for[place].append(gate)
                self._waits_for.append([*places, *([] if gate is None else [gate])])
                gate = len(self._waits_for) - 1
        self._awaited_by: list[list[int]] = [[] for _ in self._waits_for]
        for node, awaited in enumerate(self._waits_for):
            for each in awaited:
                self._awaited_by[each].append(node)

    def places(self) -> Iterator[int]:
        """Each posting's place, once: of those that wait for nothing more, always the
        first by day."""
        left = [len(awaited) for awaited in self._waits_for]
        done = [False] * len(left)
        ready = [node for node in range(self._postings) if not left[node]]
        first_waiting = 0
        while True:
            while ready:
                place = heappop(ready)
                if done[place]:
                    continue
                yield place
                self._finish(place, left, done, ready)
            while first_waiting < self._postings and done[first_waiting]:
                first_waiting += 1
            if first_waiting == self._postings:
                return
            heappush(ready, self._first_of_a_cycle(first_waiting, done))

    def _finish(
        self, place: int, left: list[int], done: list[bool], ready: list[int]
    ) -> None:
        finished = [place]
        while finished:
            node = finished.pop()
            done[node] = True
            for waiting in self._awaited_by[node]:
                left[waiting] -= 1
                if left[waiting] or done[waiting]:
                    continue
                if waiting < self._postings:
                    heappush(ready, waiting)
                else:
                    finished.append(waiting)

    def _first_of_a_cycle(self, node: int, done: Sequence[bool]) -> int:
        """Nothing is ready, so whatever a waiting node waits for waits too, until one
        comes round again."""
        steps: dict[int, int] = {}
        path: list[int] = []
        while node not in steps:
            steps[node] = len(path)
            path.append(node)
            node = next(each for each in self._waits_for[node] if not done[each])
        return min(each for each in path[steps[node] :] if each < self._postings)


def _opened(posting: Posting, fiat: Collection[UUID]) -> HoldingKey | None:
    """The holding of units whose opening the posting adopts, if it does."""
    record = posting.record
    if (
        isinstance(record, RecordSnapshot)
        and record.purpose == "opening"
        and record.asset_id not in fiat
    ):
        return record.account_id, record.asset_id
    return None


def _layers(
    posting: Posting,
    fiat: Collection[UUID],
    unexplained: Collection[HoldingKey],
) -> Iterator[tuple[HoldingKey, _Layer]]:
    """Where the posting stands in each holding it touches: at its latest draw there,
    or, if it draws nothing, at its earliest credit. An unexplained opening counts as
    a credit of its day, so it waits for nothing."""
    if (opened := _opened(posting, fiat)) is not None:
        part = _Part.CREDITS if opened in unexplained else _Part.OPENING
        yield opened, (posting.on, part)
        return
    credited: dict[HoldingKey, date] = {}
    drawn: dict[HoldingKey, date] = {}
    for leg in posting.legs:
        if leg.holder == "transit" or leg.asset_id in fiat:
            continue
        if leg.role in BETWEEN_BUCKETS:
            continue
        holding = leg.holder, leg.asset_id
        if leg.quantity < 0:
            drawn[holding] = max(leg.effective_on, drawn.get(holding, date.min))
        else:
            credited[holding] = min(leg.effective_on, credited.get(holding, date.max))
    for holding, day in drawn.items():
        yield holding, (day, _Part.DRAWS)
    for holding, day in credited.items():
        if holding not in drawn:
            yield holding, (day, _Part.CREDITS)

"""Reconciling a document's sections: for each section, account and currency, the
opening balance plus the signed movements must equal the closing balance
(docs/import-pipeline.md#validation-checks).

The balances are the ``balance_snapshot`` items with a ``balance_role``. Items are
fed one chunk at a time, each with what ``checks.counted`` lets count of it: an
operation's magnitude signed by its direction or a balance as stated, and its
currency unless it is ambiguous. So a section that spans chunks is reconciled whole,
and only running totals are kept.

Nothing that could move a balance is dropped. An item the ledgers can't count,
for a reason it names, leaves every ledger it could belong to with insufficient
data, never a clean result or a discrepancy: an operation or a balance without an
account, a currency or an amount a ledger column holds; an operation without a
direction, or whose components may or may not be in its amount; an unclassified
item with an amount; and an item of no section the merged sections name, which
could be in any section's ledger of its account and currency. Two balances of one
role and ledger that differ are a conflict, never one replacing the other, unless
their dates tell them apart as successive.
"""

from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from enum import StrEnum
from typing import Final

from src.common.decimals import (
    LEDGER_CONTEXT,
    STORABLE_DECIMAL_STRING,
    format_decimal,
)
from src.imports.core.checks import Counted, IssueCode, ItemIssue, api_issue
from src.imports.core.results import DraftItem, MergedItem

# Items of these types change what is available, not a balance.
_NOT_MOVEMENTS: Final = frozenset({"restrict", "release"})
# Income whose amount is its net: the gross less what was withheld and charged.
_INCOME: Final = frozenset({"interest", "dividend"})
_DEDUCTIONS: Final = frozenset({"withholding", "fee"})
_ROLES: Final = ("opening", "closing")

type _Where = tuple[str | None, str | None, str | None]


class UncountedReason(StrEnum):
    """``detail.uncounted``: why no ledger can count an item."""

    ACCOUNT = "account"
    AMOUNT = "amount"
    CURRENCY = "currency"
    SIGN = "sign"
    COMPONENTS = "components"
    UNCLASSIFIED = "unclassified"
    SECTION = "section"


class StatedBalances(StrEnum):
    """``detail.unstated`` and ``detail.conflicting``: one role's balance, or both."""

    OPENING = "opening"
    CLOSING = "closing"
    OPENING_AND_CLOSING = "opening_and_closing"


@dataclass(frozen=True, slots=True)
class _LedgerKey:
    """A section's account in one currency. ``section_ref`` is ``None`` for an
    item of no section the merged sections name."""

    section_ref: str | None
    account_ref: str
    currency: str

    def patterns(self) -> tuple[_Where, ...]:
        """Each pattern of an uncounted item this ledger could hold it by: its
        section or none named, its account and currency, either one unknown, or
        both."""
        account, currency = self.account_ref, self.currency
        return tuple(
            (section, held_account, held_currency)
            for section in dict.fromkeys((self.section_ref, None))
            for held_account in (account, None)
            for held_currency in (currency, None)
        )

    @property
    def pair(self) -> tuple[str, str]:
        return (self.account_ref, self.currency)


@dataclass(frozen=True, slots=True)
class _Uncounted:
    """An item that could move a balance, but that no ledger can count, and why.
    An unknown account or currency could be any. A balance without a role moves
    nothing, so it leaves no ledger unresolved: it has an issue only alone."""

    seq: int
    where: _Where
    reason: UncountedReason
    moves: bool


@dataclass(slots=True)
class _Stated:
    """The balances of one role a ledger states: by each date they have, and, for
    those without one, up to two of their amounts, enough to tell whether any
    differs from another. ``first`` and ``last`` are the amounts fed first and
    last."""

    by_day: dict[str, Decimal] = field(default_factory=dict[str, Decimal])
    undated: set[Decimal] = field(default_factory=set[Decimal])
    every: set[Decimal] = field(default_factory=set[Decimal])
    first: Decimal | None = None
    last: Decimal | None = None

    def conflicts(self, on: str | None, amount: Decimal) -> bool:
        """Whether a balance of ``amount`` on ``on`` differs from one it can't be
        told to be of another period than: one of its date, or one without a
        date, or, without a date of its own, any."""
        if on is None:
            return bool(self.every - {amount})
        return self.by_day.get(on, amount) != amount or bool(self.undated - {amount})

    def conflict_day(self, on: str | None, amount: Decimal) -> str | None:
        """The date a conflict is established on: the balance's own, or else the
        earliest a differing balance has. ``None`` if neither has one."""
        if on is not None:
            return on
        return min((day for day, v in self.by_day.items() if v != amount), default=None)

    def add(self, on: str | None, amount: Decimal) -> None:
        _keep_two(self.every, amount)
        if self.first is None:
            self.first = amount
        self.last = amount
        if on is None:
            _keep_two(self.undated, amount)
        else:
            self.by_day.setdefault(on, amount)

    def earliest(self) -> Decimal | None:
        """The balance of the earliest date, whatever order they come in, or else
        the first."""
        if not self.by_day:
            return self.first
        return self.by_day[min(self.by_day)]

    def latest(self) -> Decimal | None:
        """The balance of the latest date, or else the last."""
        if not self.by_day:
            return self.last
        return self.by_day[max(self.by_day)]


def _keep_two(amounts: set[Decimal], amount: Decimal) -> None:
    """Two distinct amounts tell whether any third differs from one of them."""
    if len(amounts) < 2:
        amounts.add(amount)


@dataclass(slots=True)
class _Ledger:
    """One section's account in one currency. A statement of several periods
    states a balance at each one's start and end: the first opening and the last
    closing bound them all. A balance without a role between them is left out.
    ``stated`` keeps each role's balances, and ``conflicts`` the date of each
    role stated twice with different amounts that no dates tell apart, if either
    has one. The opening is the earliest one, and the closing the latest, whatever
    order the statement gives its periods in."""

    movements: Decimal = Decimal(0)
    balance_seqs: list[int] = field(default_factory=list[int])
    roleless_seqs: list[int] = field(default_factory=list[int])
    movement_seqs: list[int] = field(default_factory=list[int])
    stated: dict[str, _Stated] = field(default_factory=dict[str, _Stated])
    conflicts: dict[str, str | None] = field(default_factory=dict[str, str | None])

    def moving_seqs(self) -> list[int]:
        return [*self.balance_seqs, *self.movement_seqs]

    @property
    def opening(self) -> Decimal | None:
        stated = self.stated.get("opening")
        return None if stated is None else stated.earliest()

    @property
    def closing(self) -> Decimal | None:
        stated = self.stated.get("closing")
        return None if stated is None else stated.latest()


class Reconciliation:
    """The running totals of an attempt's ledgers, fed its items in order.
    ``section_refs`` are the merged sections': an item of another section, or of
    none, could be in any of them."""

    def __init__(self, section_refs: Collection[str]) -> None:
        self._section_refs = frozenset(section_refs)
        self._ledgers: dict[_LedgerKey, _Ledger] = {}
        self._uncounted: list[_Uncounted] = []

    def add(self, entry: MergedItem, counted: Counted) -> None:
        """An item, with what may be counted of it."""
        item = entry.item
        if item.kind == "balance_snapshot":
            self._add_balance(entry.seq, item, counted)
        elif item.kind == "operation" and item.type not in _NOT_MOVEMENTS:
            self._add_movement(entry.seq, item, counted)
        elif item.kind == "unclassified" and item.amount is not None:
            self._uncount(
                entry.seq, item, counted.currency, UncountedReason.UNCLASSIFIED
            )

    def issues(self) -> dict[int, list[ItemIssue]]:
        """The issues by item ``seq``, read without changing the totals. Each
        uncounted item has one of its own. Each ledger's goes on its balances,
        or with none on its movements, and counts its uncounted items, so no issue
        grows with the items."""
        unplaced = self._unplaced()
        found: dict[int, list[ItemIssue]] = {}
        for seq, issue in [
            *self._uncounted_issues(unplaced),
            *self._ledger_issues(unplaced),
        ]:
            found.setdefault(seq, []).append(issue)
        return dict(sorted(found.items()))

    def _unplaced(self) -> dict[_LedgerKey, _Ledger]:
        """The ledgers of no named section that another section's could hold:
        not reconciled, as their items could be in either."""
        named = {key.pair for key in self._ledgers if key.section_ref is not None}
        return {
            key: ledger
            for key, ledger in self._ledgers.items()
            if key.section_ref is None and key.pair in named
        }

    def _uncounted_issues(
        self, unplaced: Mapping[_LedgerKey, _Ledger]
    ) -> list[tuple[int, ItemIssue]]:
        covered = {pattern for key in self._ledgers for pattern in key.patterns()}
        uncounted = [u for u in self._uncounted if u.moves or u.where not in covered]
        uncounted += [
            _Uncounted(
                seq,
                (None, key.account_ref, key.currency),
                UncountedReason.SECTION,
                True,
            )
            for key, ledger in unplaced.items()
            for seq in ledger.moving_seqs()
        ]
        return [(u.seq, _uncounted_issue(u)) for u in uncounted]

    def _ledger_issues(
        self, unplaced: Mapping[_LedgerKey, _Ledger]
    ) -> list[tuple[int, ItemIssue]]:
        moving = Counter(u.where for u in self._uncounted if u.moves)
        unsectioned: Counter[tuple[str, str]] = Counter()
        for key, ledger in unplaced.items():
            unsectioned[key.pair] += len(ledger.moving_seqs())
        found: list[tuple[int, ItemIssue]] = []
        for key, ledger in self._ledgers.items():
            if key in unplaced:
                continue
            held = sum(moving[pattern] for pattern in key.patterns())
            if key.section_ref is not None:
                held += unsectioned[key.pair]
            holders = ledger.balance_seqs or [
                *ledger.roleless_seqs,
                *ledger.movement_seqs,
            ]
            issues = _ledger_issue(key, ledger, held)
            found += [(seq, issue) for seq in holders for issue in issues]
        return found

    def _add_balance(self, seq: int, item: DraftItem, counted: Counted) -> None:
        reason = _uncountable(item, counted)
        if reason is not None:
            self._uncount(
                seq, item, counted.currency, reason, moves=item.balance_role is not None
            )
            return
        signed, ledger = counted.signed, self._ledger(item, counted.currency)
        if signed is None or ledger is None:
            return
        role = item.balance_role
        if role is None:
            ledger.roleless_seqs.append(seq)
            return
        ledger.balance_seqs.append(seq)
        on = counted.balance_on
        stated = ledger.stated.setdefault(role, _Stated())
        if stated.conflicts(on, signed):
            ledger.conflicts.setdefault(role, stated.conflict_day(on, signed))
        stated.add(on, signed)

    def _add_movement(self, seq: int, item: DraftItem, counted: Counted) -> None:
        reason = _uncountable(item, counted)
        if reason is None and item.components and not is_net_income(item, counted):
            reason = UncountedReason.COMPONENTS
        if reason is not None:
            self._uncount(seq, item, counted.currency, reason)
            return
        signed, ledger = counted.signed, self._ledger(item, counted.currency)
        if signed is None or ledger is None:
            return
        ledger.movement_seqs.append(seq)
        with localcontext(LEDGER_CONTEXT):
            ledger.movements += signed

    def _uncount(
        self,
        seq: int,
        item: DraftItem,
        currency: str | None,
        reason: UncountedReason,
        *,
        moves: bool = True,
    ) -> None:
        """An ambiguous currency is unknown: it could be any ledger's."""
        where = (self._section_of(item), item.account_ref, currency)
        self._uncounted.append(_Uncounted(seq, where, reason, moves))

    def _ledger(self, item: DraftItem, currency: str | None) -> _Ledger | None:
        if item.account_ref is None or currency is None:
            return None
        key = _LedgerKey(self._section_of(item), item.account_ref, currency)
        return self._ledgers.setdefault(key, _Ledger())

    def _section_of(self, item: DraftItem) -> str | None:
        """The item's section, if a merged section names it."""
        section = item.section_ref
        return section if section in self._section_refs else None


def _uncountable(item: DraftItem, counted: Counted) -> UncountedReason | None:
    """Why no ledger can count the item, or ``None``."""
    if item.account_ref is None:
        return UncountedReason.ACCOUNT
    if item.amount is None or not STORABLE_DECIMAL_STRING.fullmatch(item.amount):
        return UncountedReason.AMOUNT
    if counted.currency is None:
        return UncountedReason.CURRENCY
    if counted.signed is None:
        return UncountedReason.SIGN
    return None


def is_net_income(item: DraftItem, counted: Counted) -> bool:
    """Whether the item is income whose amount is its one gross less its
    withholdings and fees, all in its currency: the net, counted once. Otherwise
    nothing says whether a component is in the amount, added to it, or booked on
    another line."""
    signed = counted.signed
    if item.type not in _INCOME or signed is None or signed.is_signed():
        return False
    gross = [c for c in item.components if c.component == "gross"]
    others = [c for c in item.components if c.component != "gross"]
    if len(gross) != 1 or any(c.component not in _DEDUCTIONS for c in others):
        return False
    if any(
        c.currency != counted.currency
        or not STORABLE_DECIMAL_STRING.fullmatch(c.amount)
        for c in item.components
    ):
        return False
    # A deduction is its magnitude: one written negative never adds to the gross.
    with localcontext(LEDGER_CONTEXT):
        net = Decimal(gross[0].amount) - sum(
            (Decimal(c.amount).copy_abs() for c in others), Decimal(0)
        )
    return net == signed


def _where(where: _Where) -> dict[str, str]:
    named = zip(("section_ref", "account_ref", "currency"), where, strict=True)
    return {name: value for name, value in named if value is not None}


def _uncounted_issue(uncounted: _Uncounted) -> ItemIssue:
    return api_issue(
        IssueCode.RECONCILIATION_INSUFFICIENT_DATA,
        detail={**_where(uncounted.where), "uncounted": uncounted.reason},
    )


def _ledger_issue(key: _LedgerKey, ledger: _Ledger, uncounted: int) -> list[ItemIssue]:
    """A conflict between balances, and then, beside it, what leaves the ledger
    insufficient: a conflict never hides an uncounted item or a balance left
    unstated. Without a conflict, insufficient data, or else a discrepancy."""
    where = _where((key.section_ref, key.account_ref, key.currency))
    if not ledger.conflicts:
        found = _balance_issue(where, ledger, uncounted)
        return [] if found is None else [found]
    insufficient = _insufficient(dict(where), ledger, uncounted)
    return [
        _conflict(dict(where), ledger.conflicts),
        *([] if insufficient is None else [insufficient]),
    ]


def _stated_balances(roles: Iterable[str]) -> StatedBalances:
    return StatedBalances("_and_".join(roles))


def _insufficient(
    detail: dict[str, str], ledger: _Ledger, uncounted: int
) -> ItemIssue | None:
    unstated = [
        role
        for role, balance in (("opening", ledger.opening), ("closing", ledger.closing))
        if balance is None
    ]
    if unstated:
        detail["unstated"] = _stated_balances(unstated)
    if uncounted:
        detail["uncounted_items"] = str(uncounted)
    if unstated or uncounted:
        return api_issue(IssueCode.RECONCILIATION_INSUFFICIENT_DATA, detail=detail)
    return None


def _balance_issue(
    detail: dict[str, str], ledger: _Ledger, uncounted: int
) -> ItemIssue | None:
    insufficient = _insufficient(detail, ledger, uncounted)
    if insufficient is not None or ledger.opening is None or ledger.closing is None:
        return insufficient
    with localcontext(LEDGER_CONTEXT):
        difference = ledger.closing - (ledger.opening + ledger.movements)
    if difference == 0:
        return None
    return api_issue(
        IssueCode.RECONCILIATION_DISCREPANCY,
        ("amount",),
        {
            **detail,
            "opening": format_decimal(ledger.opening),
            "movements": format_decimal(ledger.movements),
            "closing": format_decimal(ledger.closing),
            "difference": format_decimal(difference),
        },
    )


def _conflict(detail: dict[str, str], conflicts: dict[str, str | None]) -> ItemIssue:
    """Two balances of one role and date that differ can't both be opening plus
    movements: a discrepancy, whichever is right."""
    roles = [role for role in _ROLES if role in conflicts]
    days = [day for day in dict.fromkeys(conflicts[role] for role in roles) if day]
    named: dict[str, str] = {"conflicting": _stated_balances(roles)}
    if days:
        named["on"] = "_and_".join(days)
    return api_issue(
        IssueCode.RECONCILIATION_DISCREPANCY, ("amount",), {**detail, **named}
    )

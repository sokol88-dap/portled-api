"""Reconciling a document's sections: for each section, account and currency, the
opening balance plus the signed movements must equal the closing balance
(docs/import-pipeline.md#validation-checks).

The balances are the ``balance_snapshot`` items with a ``balance_role``. Items are
fed one chunk at a time, each with what ``checks.counted`` lets count of it: its
amount signed as its evidence shows it, and its currency if its evidence and its
context support it. So a section that spans chunks is reconciled whole, and only
running totals are kept.

Nothing that could move a balance is dropped. An item the ledgers can't count,
for a reason it names, leaves every ledger it could belong to with insufficient
data, never a clean result or a discrepancy: an operation or a balance without an
account, a currency, an amount a ledger column holds, or one agreed sign; an
operation whose components may or may not be in its amount; and an unclassified
item with an amount.
"""

from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from typing import Final

from src.common.decimals import (
    LEDGER_CONTEXT,
    STORABLE_DECIMAL_STRING,
    format_decimal,
    is_storable,
)
from src.imports.core.checks import Counted, IssueCode, ItemIssue, api_issue
from src.imports.core.results import DraftItem, MergedItem

# Items of these types change what is available, not a balance.
_NOT_MOVEMENTS: Final = frozenset({"restrict", "release"})
# Income whose amount is its net: the gross less what was withheld and charged.
_INCOME: Final = frozenset({"interest", "dividend"})
_DEDUCTIONS: Final = frozenset({"withholding", "fee"})

type _Where = tuple[str | None, str | None, str | None]


@dataclass(frozen=True, slots=True)
class _LedgerKey:
    section_ref: str | None
    account_ref: str
    currency: str

    def patterns(self) -> tuple[_Where, ...]:
        """Each pattern of an uncounted item this ledger could hold it by: its
        account and currency, either one unknown, or both."""
        section, account, currency = self.section_ref, self.account_ref, self.currency
        return (
            (section, account, currency),
            (section, account, None),
            (section, None, currency),
            (section, None, None),
        )


@dataclass(frozen=True, slots=True)
class _Uncounted:
    """An item that could move a balance, but that no ledger can count, and why.
    An unknown account or currency could be any. A balance without a role moves
    nothing, so it leaves no ledger unresolved: it has an issue only alone."""

    seq: int
    where: _Where
    reason: str
    moves: bool


@dataclass(slots=True)
class _Ledger:
    """One section's account in one currency. A statement of several periods
    states a balance at each one's start and end: the first opening and the last
    closing bound them all. A balance without a role between them is left out."""

    opening: Decimal | None = None
    closing: Decimal | None = None
    movements: Decimal = Decimal(0)
    balance_seqs: list[int] = field(default_factory=list[int])
    roleless_seqs: list[int] = field(default_factory=list[int])
    movement_seqs: list[int] = field(default_factory=list[int])


class Reconciliation:
    """The running totals of an attempt's ledgers, fed its items in order."""

    def __init__(self) -> None:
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
            self._uncount(entry.seq, item, counted.currency, "unclassified")

    def issues(self) -> dict[int, list[ItemIssue]]:
        """The issues by item ``seq``, read without changing the totals. Each
        uncounted item has one of its own. Each ledger's goes on its balances,
        or with none on its movements, and counts its uncounted items, so no issue
        grows with the items."""
        covered = {pattern for key in self._ledgers for pattern in key.patterns()}
        moving = Counter(u.where for u in self._uncounted if u.moves)
        found: dict[int, list[ItemIssue]] = {}
        for uncounted in self._uncounted:
            if uncounted.moves or uncounted.where not in covered:
                found.setdefault(uncounted.seq, []).append(_uncounted_issue(uncounted))
        for key, ledger in self._ledgers.items():
            held = sum(moving[pattern] for pattern in key.patterns())
            issue = _ledger_issue(key, ledger, held)
            if issue is None:
                continue
            holders = ledger.balance_seqs or [
                *ledger.roleless_seqs,
                *ledger.movement_seqs,
            ]
            for seq in holders:
                found.setdefault(seq, []).append(issue)
        return dict(sorted(found.items()))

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
        if item.balance_role is None:
            ledger.roleless_seqs.append(seq)
            return
        ledger.balance_seqs.append(seq)
        if item.balance_role == "closing":
            ledger.closing = signed
        elif ledger.opening is None:
            ledger.opening = signed

    def _add_movement(self, seq: int, item: DraftItem, counted: Counted) -> None:
        reason = _uncountable(item, counted)
        if reason is None and item.components and not _net_income(item, counted):
            reason = "components"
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
        reason: str,
        *,
        moves: bool = True,
    ) -> None:
        """An unsupported currency is unknown: it could be any ledger's."""
        where = (item.section_ref, item.account_ref, currency)
        self._uncounted.append(_Uncounted(seq, where, reason, moves))

    def _ledger(self, item: DraftItem, currency: str | None) -> _Ledger | None:
        if item.account_ref is None or currency is None:
            return None
        key = _LedgerKey(item.section_ref, item.account_ref, currency)
        return self._ledgers.setdefault(key, _Ledger())


def _uncountable(item: DraftItem, counted: Counted) -> str | None:
    """Why no ledger can count the item, or ``None``."""
    if item.account_ref is None:
        return "account"
    if item.amount is None or not STORABLE_DECIMAL_STRING.fullmatch(item.amount):
        return "amount"
    if counted.currency is None:
        return "currency"
    if counted.signed is None or not is_storable(counted.signed):
        return "sign"
    return None


def _net_income(item: DraftItem, counted: Counted) -> bool:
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
    with localcontext(LEDGER_CONTEXT):
        net = Decimal(gross[0].amount) - sum(
            (Decimal(c.amount) for c in others), Decimal(0)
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


def _ledger_issue(key: _LedgerKey, ledger: _Ledger, uncounted: int) -> ItemIssue | None:
    detail = _where((key.section_ref, key.account_ref, key.currency))
    unstated = [
        role
        for role, balance in (("opening", ledger.opening), ("closing", ledger.closing))
        if balance is None
    ]
    if unstated:
        detail["unstated"] = "_and_".join(unstated)
    if uncounted:
        detail["uncounted_items"] = str(uncounted)
    if ledger.opening is None or ledger.closing is None or uncounted:
        return api_issue(IssueCode.RECONCILIATION_INSUFFICIENT_DATA, detail=detail)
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

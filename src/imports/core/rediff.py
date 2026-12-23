"""What a re-extraction changed, and what is left of the owner's review
(docs/import-pipeline.md#re-extraction).

The items of the new draft are compared with those of the draft before it, as the
extractor stated both. The owner's edits aren't compared: they are kept, or not.
"""

from collections import defaultdict
from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Final
from uuid import UUID

from src.common.fingerprints import fingerprint
from src.imports.core.facts import reupload_key
from src.imports.core.matching import Decision
from src.imports.core.results import DraftAccount, Evidence, Fragment, MergedItem

# The edits that name an account of the document by its ref.
_ACCOUNT_REFS: Final = ("account_ref", "counter_account_ref")
# The fields whose citation is the item's own row.
_VALUES: Final = frozenset({"amount", "quantity"})


@dataclass(frozen=True, slots=True)
class Fingerprint:
    """What identifies an item. ``account`` is the owner's, whatever ref the attempt
    gave it, and ``locator`` that of the primary evidence: the first fragment cited
    for the item's amount or units, or else the first one cited."""

    kind: str
    type: str | None
    account: UUID | None
    booked_on: str | None
    value_on: str | None
    document_date: str | None
    amount: Decimal | None
    currency: str | None
    locator: str


@dataclass(frozen=True, slots=True)
class Extracted:
    """An item of one attempt, to be compared with another's. ``details`` are its
    other fields and all its evidence."""

    seq: int
    fingerprint: Fingerprint
    details: tuple[object, ...]


@dataclass(frozen=True, slots=True)
class Rediff:
    """Two drafts compared, by ``seq``: the earlier item of each later one that is
    ``unchanged``, the later items that are ``changed``, and the earlier ones that
    are ``withdrawn``. Any other later item is new."""

    unchanged: dict[int, int]
    changed: frozenset[int]
    withdrawn: frozenset[int]


@dataclass(frozen=True, slots=True)
class Reviewed:
    """What the owner has said of a draft's items, and the revision since which an
    item has changed, by ``seq``."""

    edits: Mapping[int, dict[str, object]]
    decisions: Mapping[int, Decision]
    changed_since: Mapping[int, int]


def extracted(
    entry: MergedItem,
    fragments: Mapping[str, Fragment],
    accounts: Mapping[str, UUID],
    stated: Mapping[str, DraftAccount],
) -> Extracted:
    """``fragments`` holds every fragment the item cites, ``accounts`` the owner's
    account of each mapped ref, and ``stated`` the document's accounts, from
    ``as_stated``. The names an attempt gives its own parts are left out: the item's
    number, its section and its fragments. So are the extractor's issues, which are
    no part of what the document states."""
    item = entry.item
    evidence = [
        [
            fragments[cited.fragment_ref].locator,
            sorted(cited.fields),
            fragments[cited.fragment_ref].text
            if cited.excerpt is None
            else cited.excerpt,
        ]
        for cited in entry.evidence
    ]

    def account(ref: str | None) -> UUID | DraftAccount | str | None:
        """An account nobody has mapped is only known by its ref and by what the
        document states of it, if it lists the account at all."""
        if ref is None:
            return None
        return accounts.get(ref) or stated.get(ref, ref)

    return Extracted(
        entry.seq,
        Fingerprint(
            kind=item.kind,
            type=item.type,
            account=accounts.get(item.account_ref or ""),
            booked_on=item.booked_on,
            value_on=item.value_on,
            document_date=item.document_date,
            amount=None if item.amount is None else Decimal(item.amount),
            currency=item.currency,
            locator=fragments[_primary(entry.evidence).fragment_ref].locator,
        ),
        (
            reupload_key(item.kind, item.type, item.model_dump(mode="json")),
            account(item.account_ref),
            account(item.counter_account_ref),
            # A digest, because a large attempt's texts are never all in memory.
            fingerprint(
                {
                    "description": item.description,
                    "reason": item.reason,
                    "evidence": sorted(evidence),
                }
            ),
        ),
    )


def _primary(evidence: Sequence[Evidence]) -> Evidence:
    """An item may cite the heading that names its account before its own row."""
    shows_value = (cited for cited in evidence if _VALUES & set(cited.fields))
    return next(shows_value, evidence[0])


def rediff(earlier: Sequence[Extracted], later: Sequence[Extracted]) -> Rediff:
    """Compare the items of two drafts.

    An unchanged item has the same fingerprint, details and evidence. Rows that
    nothing tells apart are unchanged only while there are as many of them: otherwise
    nothing says whose decision is whose.

    Any other later item is changed, not new, if an earlier one had its place or its
    facts, however many there are: the owner may have refused a row that now comes
    back as two items. Each stands for one earlier item at most: one with the same
    fingerprint, or else with the same facts at another place, or else at the same
    place with other facts, in the document's order. The earlier items that are left
    are withdrawn.
    """
    before = {item.seq: item for item in earlier}
    after = {item.seq: item for item in later}
    unchanged: dict[int, int] = {}
    for old, new in _alike(before, after, lambda item: replace(item, seq=0)):
        if len(old) == len(new):
            unchanged |= dict(zip(new, old, strict=True))
    _leave_out(before, after, unchanged)
    places = {_place(item) for item in earlier}
    facts = {_facts(item) for item in earlier}
    changed = frozenset(
        seq
        for seq, item in after.items()
        if _place(item) in places or _facts(item) in facts
    )
    keys: tuple[Callable[[Extracted], Hashable], ...] = (
        lambda item: item.fingerprint,
        _facts,
        _place,
    )
    for key in keys:
        paired: dict[int, int] = {}
        for old, new in _alike(before, after, key):
            # As many as both drafts have.
            paired |= dict(zip(new, old, strict=False))
        _leave_out(before, after, paired)
    return Rediff(unchanged, changed, frozenset(before))


def _place(item: Extracted) -> str:
    return item.fingerprint.locator


def _facts(item: Extracted) -> Fingerprint:
    """The fingerprint wherever the item is."""
    return replace(item.fingerprint, locator="")


def _alike(
    before: Mapping[int, Extracted],
    after: Mapping[int, Extracted],
    key: Callable[[Extracted], Hashable],
) -> list[tuple[list[int], list[int]]]:
    """The items of both drafts that share a key, by ``seq``, in order."""
    olds, news = _grouped(before.values(), key), _grouped(after.values(), key)
    return [(old, news[shared]) for shared, old in olds.items() if shared in news]


def _grouped(
    items: Iterable[Extracted], key: Callable[[Extracted], Hashable]
) -> dict[Hashable, list[int]]:
    groups: defaultdict[Hashable, list[int]] = defaultdict(list)
    for item in items:
        groups[key(item)].append(item.seq)
    return dict(groups)


def _leave_out(
    before: dict[int, Extracted], after: dict[int, Extracted], paired: Mapping[int, int]
) -> None:
    for new, old in paired.items():
        del after[new], before[old]


def as_stated(accounts: Mapping[str, DraftAccount]) -> dict[str, DraftAccount]:
    """The accounts without the extractor's suggestions, which are not what the
    document states."""
    return {
        ref: account.model_copy(update={"suggested_account_id": None})
        for ref, account in accounts.items()
    }


def restated_accounts(
    earlier: Mapping[str, DraftAccount], later: Mapping[str, DraftAccount]
) -> frozenset[str]:
    """The refs that may name another account of the document now: the two attempts
    state it differently, or only one of them does."""
    return _differing(as_stated(earlier), as_stated(later))


def remapped_accounts(
    earlier: Mapping[str, UUID], later: Mapping[str, UUID]
) -> frozenset[str]:
    """The refs that stand for another account of the owner's now, or for one where
    they stood for none, or for none any more."""
    return _differing(earlier, later)


def _differing(
    earlier: Mapping[str, object], later: Mapping[str, object]
) -> frozenset[str]:
    return frozenset(
        ref
        for ref in earlier.keys() | later.keys()
        if earlier.get(ref) != later.get(ref)
    )


def carried_over(
    found: Rediff, reviewed: Reviewed, revision: int, moved: frozenset[str]
) -> Reviewed:
    """What is left of the earlier draft's review, by the later items' ``seq``.

    An unchanged item keeps everything, unless its edits name an account ref that has
    ``moved``: it was restated or remapped, so the item could go to an account the
    owner never chose. A changed one keeps nothing, and has changed since
    ``revision``, the import's when it was extracted again. A pair's decision is kept
    only if both legs are unchanged. Otherwise the unchanged leg keeps only its
    edits, and goes back to review with the other.
    """
    now: dict[int, int] = {}
    edits: dict[int, dict[str, object]] = {}
    changed_since = dict.fromkeys(found.changed, revision)
    for new, old in found.unchanged.items():
        edited = reviewed.edits.get(old, {})
        if any(edited.get(name) in moved for name in _ACCOUNT_REFS):
            changed_since[new] = revision
            continue
        now[old] = new
        if edited:
            edits[new] = edited
        if old in reviewed.changed_since:
            changed_since[new] = reviewed.changed_since[old]
    decisions: dict[int, Decision] = {}
    for old, decision in reviewed.decisions.items():
        if old not in now:
            continue
        if decision.with_seq is None:
            decisions[now[old]] = decision
        elif decision.with_seq in now:
            decisions[now[old]] = replace(decision, with_seq=now[decision.with_seq])
        else:
            changed_since[now[old]] = revision
    return Reviewed(edits, decisions, changed_since)

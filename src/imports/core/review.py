"""The owner's review of a draft (docs/import-pipeline.md#review): their edits laid
over what was extracted, and which decisions an item can have."""

from collections.abc import Collection, Mapping
from dataclasses import replace
from enum import StrEnum

from src.common.errors import MISSING, NOT_APPLICABLE, NOT_CLASSIFIED, NOT_JOINABLE
from src.imports.core.facts import ItemFacts
from src.imports.core.joining import may_join
from src.imports.core.matching import TARGET_KINDS, Decision, Target
from src.imports.core.results import DraftItem, MergedItem


class ItemStatus(StrEnum):
    PENDING = "pending"
    DECIDED = "decided"
    # The import's latest extraction no longer has it.
    WITHDRAWN = "withdrawn"


def with_edits(entry: MergedItem, edits: Mapping[str, object]) -> MergedItem:
    """``edits`` holds the new value of each field the owner edited, in the
    contract's form. ``None`` clears one."""
    if not edits:
        return entry
    stated = {**entry.item.model_dump(mode="json"), **edits}
    return replace(
        entry,
        item=DraftItem.model_validate(stated),
        edited=frozenset(edits),
        extracted=entry.item,
    )


def refusal(
    decision: Decision, item: ItemFacts, partner: ItemFacts | None
) -> tuple[str, str] | None:
    """Why the item, joined to ``partner`` if it has one, can't have the decision:
    the field at fault and its reason. Candidates and blocking issues refuse none:
    the owner overrules them."""
    if partner is not None and not may_join(item, partner):
        return "with_item_id", NOT_JOINABLE
    target = decision.target
    if target is not None and target.kind != TARGET_KINDS[item.kind]:
        return "target_id", NOT_APPLICABLE
    if decision.decision != "create":
        return None
    if item.kind == "unclassified":
        return "decision", NOT_CLASSIFIED
    if item.kind == "operation":
        if item.type is None:
            return "decision", NOT_CLASSIFIED
        if partner is None and item.needs_other_leg:
            return "with_item_id", MISSING
    if decision.adopt_as_opening and item.kind != "balance_snapshot":
        return "adopt_as_opening", NOT_APPLICABLE
    return None


def is_linked_elsewhere(
    decisions: Mapping[int, Decision], target: Target, unit: Collection[int]
) -> bool:
    """Whether an item outside ``unit`` is linked to the record."""
    return any(
        each.target == target for seq, each in decisions.items() if seq not in unit
    )


def decide(
    decisions: Mapping[int, Decision], unit: tuple[int, ...], decision: Decision
) -> dict[int, Decision]:
    """The decisions once ``unit``, one item or two joined legs by ``seq``, has this
    one. A former partner that is left out of the unit is no longer in a pair."""
    after = dict(decisions)
    for seq in unit:
        former = decisions.get(seq)
        if former is None or former.with_seq is None or former.with_seq in unit:
            continue
        _part(after, former.with_seq)
    for seq, other in zip(unit, reversed(unit), strict=True):
        after[seq] = replace(decision, with_seq=None if other == seq else other)
    return after


def still_held(
    decisions: Mapping[int, Decision], facts: Mapping[int, ItemFacts]
) -> dict[int, Decision]:
    """The decisions that ``facts`` still allow, after an edit or a mapping changed
    them. Both legs of a pair lose theirs together."""
    after = dict(decisions)
    for seq, decision in decisions.items():
        partner = None if decision.with_seq is None else facts[decision.with_seq]
        if refusal(decision, facts[seq], partner) is not None:
            _part(after, seq)
    return after


def _part(decisions: dict[int, Decision], seq: int) -> None:
    """Take the item out of its pair. A skip needs no partner, so it stays."""
    decision = decisions[seq]
    if decision.decision == "skip":
        decisions[seq] = replace(decision, with_seq=None)
    else:
        del decisions[seq]

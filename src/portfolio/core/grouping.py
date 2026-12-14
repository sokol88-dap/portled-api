"""Valued holdings grouped for the portfolio summary (docs/api.md#ledger-and-portfolio)."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from src.portfolio.core.valuation import Totals, Valuation, total_valuations

type GroupBy = Literal["account_kind", "institution", "country", "currency"]


@dataclass(frozen=True, slots=True)
class Location:
    """The account a holding is at, as far as grouping goes. The country is where
    the account keeps its assets, or else its institution's."""

    kind: str
    institution_id: UUID | None
    custody_country: str | None
    institution_country: str | None


@dataclass(frozen=True, slots=True)
class Group:
    key: str | None
    totals: Totals


def group_key(
    by: GroupBy, location: Location | None, valuation: Valuation
) -> str | None:
    """The group a holding at ``location`` belongs to. Units in transit are at no
    account, so only their currency groups them. A holding is in the currency
    it is priced in, before any FX step."""
    if by == "currency":
        return valuation.currency
    if location is None:
        return None
    match by:
        case "account_kind":
            return location.kind
        case "institution":
            institution = location.institution_id
            return None if institution is None else str(institution)
        case "country":
            return location.custody_country or location.institution_country


def group_valuations(keyed: Iterable[tuple[str | None, Valuation]]) -> list[Group]:
    """The totals of each key's holdings, by key; those with none come last."""
    grouped: defaultdict[str | None, list[Valuation]] = defaultdict(list)
    for key, valuation in keyed:
        grouped[key].append(valuation)
    return [
        Group(key, total_valuations(valuations))
        for key, valuations in sorted(
            grouped.items(), key=lambda group: (group[0] is None, group[0] or "")
        )
    ]

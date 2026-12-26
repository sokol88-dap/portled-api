"""An asset that a request names by its ID, or, for cash, by its currency
(docs/api.md#ledger-and-portfolio)."""

from collections.abc import Container, Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from src.common.errors import AMBIGUOUS_ASSET, MISSING, UNKNOWN_CURRENCY


class AssetOrCurrency(Protocol):
    """A part of a request that takes exactly one of the two."""

    @property
    def asset_id(self) -> UUID | None: ...

    @property
    def currency(self) -> str | None: ...


@dataclass(frozen=True, slots=True)
class NamedAsset:
    """What a part of a request sent. ``path`` is the part's place in the body, such
    as ``fees.0.``, and empty for the body itself. A trade names its cash by a
    currency only, in ``currency_field``."""

    asset_id: UUID | None
    currency: str | None
    path: str = ""
    currency_field: str = "currency"


def named_asset(part: AssetOrCurrency, path: str = "") -> NamedAsset:
    return NamedAsset(part.asset_id, part.currency, path)


def refused_names(
    named: Iterable[NamedAsset], known: Container[str]
) -> list[tuple[str, str]]:
    """The path and the reason of each part at fault: it names neither an asset nor a
    currency, or both, or a currency that isn't ``known``."""
    refused: list[tuple[str, str]] = []
    for part in named:
        match part.asset_id, part.currency:
            case None, None:
                refused.append((f"{part.path}asset_id", MISSING))
            case None, str() as currency if currency not in known:
                refused.append((f"{part.path}{part.currency_field}", UNKNOWN_CURRENCY))
            case UUID(), str():
                refused.append((f"{part.path}asset_id", AMBIGUOUS_ASSET))
            case _:
                pass
    return refused


def resolved_asset(part: AssetOrCurrency, fiat: Mapping[str, UUID]) -> UUID:
    """The asset sent, or the owner's fiat asset of the currency sent instead.
    ``refused_names`` has found no fault with the part."""
    if part.asset_id is not None:
        return part.asset_id
    assert part.currency is not None
    return fiat[part.currency]

"""What matching reads of a draft item (docs/import-pipeline.md#what-is-compared),
and what matching and joining measure dates by. Only structured fields are read:
no document text is interpreted (ADR-0024)."""

import json
from bisect import bisect_left
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Final
from uuid import UUID

from src.common.decimals import STORABLE_DECIMAL_STRING
from src.imports.core.checks import DraftContext, calendar_date, counted
from src.imports.core.currencies import CURRENCIES
from src.imports.core.reconciliation import is_net_income
from src.imports.core.results import DraftItem, Fragment, MergedItem
from src.ledger.core.movements import BETWEEN_BUCKETS

# The candidates stored for one item: the earliest rules first, nearest date first.
CANDIDATES_PER_ITEM: Final = 10

# A receipt follows its sending by at most this many days.
RECEIPT_DAYS: Final = 10

# A record, or the other leg of an exchange, this many days away may be the same.
NEAR_DAYS: Final = 3

# The legs that are joined: the ledger posts two of them as one operation.
_LEG_TYPES: Final = frozenset({"transfer", "fx"})

# Types that move units where the item states units and a value of them.
_UNIT_TYPES: Final = _LEG_TYPES | BETWEEN_BUCKETS

# A trade moves money one way and units the other.
_TRADE_TYPES: Final = frozenset({"buy", "sell"})

# A statement may call the receipt of a transfer either of these.
_RECEIPT_TYPES: Final = frozenset({"transfer", "cash_in"})

# The distance of a date nobody states.
_FAR: Final = date.max.toordinal()


@dataclass(frozen=True, slots=True)
class Assets:
    """The owner's fiat assets by currency, and the assets that one identifier
    value names, by that value."""

    fiat: Mapping[str, UUID]
    identified: Mapping[str, UUID]


@dataclass(frozen=True, slots=True)
class ItemContext:
    """What an item is read against: its attempt's merged sections and accounts,
    the account refs mapped to one of the owner's accounts, and the owner's
    assets."""

    draft: DraftContext
    accounts: Mapping[str, UUID]
    assets: Assets


type ReuploadKey = tuple[object, ...]


@dataclass(frozen=True, slots=True)
class ItemFacts:
    """A draft item as matching reads it. ``account``, ``counter`` and ``asset``
    are what two legs are compared by, whether or not the owner has them yet.
    ``quantity`` is an operation's magnitude, or a balance as stated. ``rows`` are
    the single rows that show the quantity."""

    seq: int
    item_id: UUID
    kind: str
    type: str | None
    direction: str | None
    account: str | None
    account_id: UUID | None
    counter: str | None
    counter_id: UUID | None
    asset: str | None
    asset_id: UUID | None
    quantity: Decimal | None
    units: bool
    day: date | None
    external_id: str | None
    rows: tuple[str, ...]
    locators: frozenset[str]
    reupload_key: ReuploadKey
    postable: bool

    @property
    def role(self) -> str | None:
        """The role of the legs that move units between buckets, for a type that
        does."""
        return self.type if self.type in BETWEEN_BUCKETS else None

    @property
    def signed(self) -> Decimal | None:
        """The quantity as a leg would have it: without a direction, unknown."""
        if self.quantity is None:
            return None
        if self.kind == "balance_snapshot" or self.role is not None:
            return self.quantity
        if self.units and self.type in _TRADE_TYPES:
            # The direction is the money's: a buy brings the units, a sell takes
            # them.
            return self.quantity if self.type == "buy" else self.quantity.copy_negate()
        if self.direction is None:
            return None
        return self.quantity if self.direction == "in" else self.quantity.copy_negate()

    @property
    def is_leg(self) -> bool:
        return (
            self.kind == "operation"
            and self.type in _LEG_TYPES
            and self.direction is not None
        )

    @property
    def needs_other_leg(self) -> bool:
        """Whether no operation can post the item alone: an exchange takes two
        legs, and a receipt alone doesn't say when it was sent."""
        return self.type == "fx" or (self.type == "transfer" and self.direction == "in")

    @property
    def receives(self) -> bool:
        return (
            self.kind == "operation"
            and self.type in _RECEIPT_TYPES
            and self.direction == "in"
        )


def item_facts(
    item_id: UUID,
    entry: MergedItem,
    fragments: Mapping[str, Fragment],
    context: ItemContext,
) -> ItemFacts:
    """``fragments`` holds every fragment the item cites."""
    item, accounts, assets = entry.item, context.accounts, context.assets
    units = _states_units(item)
    asset, asset_id = _asset(item, units, assets)
    stated = item.quantity if units else item.amount
    quantity = None
    if stated is not None and STORABLE_DECIMAL_STRING.fullmatch(stated):
        quantity = Decimal(stated)
        if item.kind != "balance_snapshot":
            quantity = quantity.copy_abs()
    day = calendar_date(item.booked_on or item.value_on)
    account_id, account = _account(item.account_ref, accounts)
    counter_id, counter = _account(item.counter_account_ref, accounts)
    shown_by = "quantity" if units else "amount"
    return ItemFacts(
        seq=entry.seq,
        item_id=item_id,
        kind=item.kind,
        type=item.type,
        direction=item.direction,
        account=account,
        account_id=account_id,
        counter=counter,
        counter_id=counter_id,
        asset=asset,
        asset_id=asset_id,
        quantity=quantity,
        units=units,
        day=day,
        external_id=item.external_id or None,
        rows=tuple(
            cited.fragment_ref
            for cited in entry.evidence
            if shown_by in cited.fields
            and _is_single_row(fragments[cited.fragment_ref])
        ),
        locators=frozenset(
            fragments[cited.fragment_ref].locator for cited in entry.evidence
        ),
        reupload_key=_extracted_key(entry.extracted or item),
        postable=_is_postable(entry, context, asset_id, quantity, day),
    )


def _extracted_key(item: DraftItem) -> ReuploadKey:
    """Of what the document states, whatever the owner has edited since: that is
    what an earlier import of the file is compared by."""
    return reupload_key(item.kind, item.type, item.model_dump(mode="json"))


def reupload_key(
    kind: str, type_: str | None, fields: Mapping[str, object]
) -> ReuploadKey:
    """The facts that tell whether two extractions of one file state the same
    item. Its account is checked against the record itself."""

    def number(name: str) -> Decimal | None:
        stated = fields.get(name)
        return None if stated is None else Decimal(str(stated))

    return (
        kind,
        type_,
        fields.get("booked_on"),
        fields.get("value_on"),
        fields.get("document_date"),
        number("amount"),
        fields.get("currency"),
        fields.get("asset_hint"),
        number("quantity"),
        number("price"),
        fields.get("direction"),
        fields.get("balance_role"),
        fields.get("external_id"),
        json.dumps([fields.get("components"), fields.get("terms")], sort_keys=True),
    )


def _states_units(item: DraftItem) -> bool:
    """Whether the item moves units of a security or a coin, not money."""
    if item.asset_hint is None or item.quantity is None:
        return False
    return (
        item.currency is None
        or item.type in _UNIT_TYPES
        or item.kind == "balance_snapshot"
    )


def _asset(
    item: DraftItem, units: bool, assets: Assets
) -> tuple[str | None, UUID | None]:
    if units:
        hint = item.asset_hint or ""
        found = assets.identified.get(hint)
        return (f"hint:{hint}" if found is None else f"asset:{found}"), found
    if item.currency not in CURRENCIES:
        return None, None
    return f"currency:{item.currency}", assets.fiat.get(item.currency)


def _account(
    ref: str | None, accounts: Mapping[str, UUID]
) -> tuple[UUID | None, str | None]:
    if ref is None:
        return None, None
    found = accounts.get(ref)
    return found, f"ref:{ref}" if found is None else str(found)


def _is_single_row(fragment: Fragment) -> bool:
    """A text fragment may hold any number of entries."""
    if fragment.kind == "table_row":
        return True
    return (
        fragment.kind != "text"
        and fragment.row_start is not None
        and fragment.row_start == fragment.row_end
    )


def _is_postable(
    entry: MergedItem,
    context: ItemContext,
    asset_id: UUID | None,
    quantity: Decimal | None,
    day: date | None,
) -> bool:
    """Whether the item states what posting it takes. Its issues, such as an
    unmapped account, are another matter: they block a clear decision."""
    item = entry.item
    if item.kind == "contract_terms":
        terms = item.terms
        return (
            terms is not None
            and calendar_date(terms.effective_on) is not None
            and terms.rate is not None
            and terms.rate_unit is not None
        )
    units = _states_units(item)
    # A fiat asset is made when it is first posted. A security must exist.
    known = asset_id is not None if units else item.currency in CURRENCIES
    if quantity is None or day is None or not known:
        return False
    if item.kind == "balance_snapshot":
        return True
    if item.kind != "operation" or item.type is None or quantity == 0:
        return False
    # Nothing says whether a component is in the amount, so the operation may
    # hold a fee that is already recorded: reconciliation doesn't count it either.
    if item.components and not is_net_income(
        item, counted(item, context.draft, entry.edited)
    ):
        return False
    if item.type in BETWEEN_BUCKETS:
        return True
    if item.type in _TRADE_TYPES:
        # The money, and units above zero of a security the owner has.
        return (
            item.direction is not None
            and not units
            and item.asset_hint in context.assets.identified
            and _is_above_zero(item.quantity)
        )
    return item.direction is not None


def _is_above_zero(stated: str | None) -> bool:
    return (
        stated is not None
        and STORABLE_DECIMAL_STRING.fullmatch(stated) is not None
        and Decimal(stated) > 0
    )


def days_apart(first: date | None, second: date | None) -> int:
    if first is None or second is None:
        return _FAR
    return abs((first - second).days)


def outward[Entry](
    entries: Sequence[Entry], ordinal: Callable[[Entry], int], day: int
) -> Iterator[Entry]:
    """``entries``, which are in date order, from the nearest to ``day`` outwards."""
    right = bisect_left(entries, day, key=ordinal)
    left = right - 1
    while left >= 0 or right < len(entries):
        if right >= len(entries) or (
            left >= 0 and day - ordinal(entries[left]) <= ordinal(entries[right]) - day
        ):
            yield entries[left]
            left -= 1
        else:
            yield entries[right]
            right += 1

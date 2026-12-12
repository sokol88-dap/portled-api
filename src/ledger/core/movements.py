"""The signed legs a plan posts, with their lots and components (docs/accounting.md#model)."""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

# An account, or the transit holder of the transfer being posted.
type Holder = UUID | Literal["transit"]
type Bucket = Literal["available", "blocked", "in_transit"]
BUCKETS: tuple[Bucket, ...] = ("available", "blocked", "in_transit")
type Role = Literal[
    "cash_in",
    "cash_out",
    "transfer_out",
    "transit_in",
    "transit_out",
    "transfer_in",
    "fx_debit",
    "fx_credit",
    "purchase",
    "payment",
    "sale",
    "proceeds",
    "interest",
    "dividend",
    "fee",
    "tax_withheld",
    "restrict",
    "release",
]


type ComponentKind = Literal["gross", "withholding", "fee"]
type LotBasis = Literal["explicit", "single_candidate", "import"]
# Some of the units a leg moves have no lot named: a correction that names their
# lots resolves them (docs/accounting.md#lots-and-cost-lineage).
type LotStatus = Literal["unresolved"]

# Legs that move units between the buckets of one holder take nothing out of it,
# and change nothing a lot accounts for.
BETWEEN_BUCKETS: frozenset[Role] = frozenset({"restrict", "release"})


@dataclass(frozen=True, slots=True)
class Component:
    """A disclosed part of the amount its leg nets. It is never posted on its own."""

    kind: ComponentKind
    asset_id: UUID
    amount: Decimal
    account_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class NewLot:
    """A lot a buy opens, with its cost known. Its asset is its movement's."""

    acquired_on: date
    original_quantity: Decimal
    cost_amount: Decimal
    cost_currency: str
    fee_amount: Decimal | None


@dataclass(frozen=True, slots=True)
class LotAllocation:
    """Part of an existing lot, or of the one the plan opens, signed like its leg."""

    lot: UUID | NewLot
    quantity: Decimal
    basis: LotBasis


@dataclass(frozen=True, slots=True)
class Movement:
    """``dated_by`` is the path of the command field its date comes from, so a
    refusal of that date names it. It is not part of the leg's value."""

    holder: Holder
    asset_id: UUID
    quantity: Decimal
    effective_on: date
    role: Role
    bucket: Bucket = "available"
    lots: tuple[LotAllocation, ...] = ()
    components: tuple[Component, ...] = ()
    lot_status: LotStatus | None = None
    dated_by: str = field(default="", compare=False)

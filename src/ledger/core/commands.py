"""One command per operation type, with resolved IDs (docs/accounting.md#operation-variants)."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import ClassVar, Literal
from uuid import UUID

type OperationType = Literal[
    "cash_in",
    "cash_out",
    "transfer",
    "fx",
    "buy",
    "sell",
    "interest",
    "dividend",
    "fee",
    "tax_withheld",
    "restrict",
    "release",
]


@dataclass(frozen=True, slots=True)
class LotPortion:
    lot_id: UUID
    quantity: Decimal


@dataclass(frozen=True, slots=True)
class ItemisedFee:
    """No ``booked_on``: the fee is booked on its operation's default date.
    ``lots`` names the lots a fee in a security or a coin is paid from."""

    account_id: UUID
    asset_id: UUID
    quantity: Decimal
    booked_on: date | None = None
    lots: tuple[LotPortion, ...] = ()


@dataclass(frozen=True, slots=True)
class FxLeg:
    account_id: UUID
    asset_id: UUID
    amount: Decimal
    booked_on: date


@dataclass(frozen=True, slots=True)
class FiatAsset:
    """An owner's fiat asset with its ISO 4217 code, as one catalog row holds them."""

    asset_id: UUID
    fiat_code: str


@dataclass(frozen=True, slots=True)
class DisclosedAmount:
    asset_id: UUID
    amount: Decimal
    account_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class IncomeComponents:
    gross: DisclosedAmount | None = None
    withholding: tuple[DisclosedAmount, ...] = ()
    fees: tuple[DisclosedAmount, ...] = ()


@dataclass(frozen=True, slots=True)
class CashIn:
    operation_type: ClassVar[OperationType] = "cash_in"

    account_id: UUID
    asset_id: UUID
    quantity: Decimal
    booked_on: date


@dataclass(frozen=True, slots=True)
class CashOut:
    operation_type: ClassVar[OperationType] = "cash_out"

    account_id: UUID
    asset_id: UUID
    quantity: Decimal
    booked_on: date


@dataclass(frozen=True, slots=True)
class Transfer:
    """No ``received_on``: the receipt is unknown, and the units stay in transit."""

    operation_type: ClassVar[OperationType] = "transfer"

    from_account_id: UUID
    to_account_id: UUID
    asset_id: UUID
    quantity: Decimal
    sent_on: date
    received_on: date | None = None
    lots: tuple[LotPortion, ...] = ()
    fees: tuple[ItemisedFee, ...] = ()


@dataclass(frozen=True, slots=True)
class Fx:
    operation_type: ClassVar[OperationType] = "fx"

    debit: FxLeg
    credit: FxLeg
    fees: tuple[ItemisedFee, ...] = ()


@dataclass(frozen=True, slots=True)
class Buy:
    operation_type: ClassVar[OperationType] = "buy"

    custody_account_id: UUID
    asset_id: UUID
    units: Decimal
    cash_account_id: UUID
    trade_currency: FiatAsset
    trade_amount: Decimal
    trade_on: date
    settle_on: date | None = None
    fees: tuple[ItemisedFee, ...] = ()


@dataclass(frozen=True, slots=True)
class Sell:
    operation_type: ClassVar[OperationType] = "sell"

    custody_account_id: UUID
    asset_id: UUID
    units: Decimal
    cash_account_id: UUID
    cash_asset_id: UUID
    proceeds: Decimal
    trade_on: date
    settle_on: date | None = None
    lots: tuple[LotPortion, ...] = ()
    fees: tuple[ItemisedFee, ...] = ()


@dataclass(frozen=True, slots=True)
class Interest:
    operation_type: ClassVar[OperationType] = "interest"

    account_id: UUID
    asset_id: UUID
    net_amount: Decimal
    booked_on: date
    components: IncomeComponents = IncomeComponents()
    related_asset_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class Dividend:
    operation_type: ClassVar[OperationType] = "dividend"

    account_id: UUID
    asset_id: UUID
    net_amount: Decimal
    booked_on: date
    components: IncomeComponents = IncomeComponents()
    related_asset_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class Fee:
    operation_type: ClassVar[OperationType] = "fee"

    account_id: UUID
    asset_id: UUID
    amount: Decimal
    booked_on: date
    related_operation_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class TaxWithheld:
    operation_type: ClassVar[OperationType] = "tax_withheld"

    account_id: UUID
    asset_id: UUID
    amount: Decimal
    booked_on: date
    related_operation_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class Restrict:
    operation_type: ClassVar[OperationType] = "restrict"

    account_id: UUID
    asset_id: UUID
    quantity: Decimal
    on: date
    evidence: str


@dataclass(frozen=True, slots=True)
class Release:
    operation_type: ClassVar[OperationType] = "release"

    account_id: UUID
    asset_id: UUID
    quantity: Decimal
    on: date
    evidence: str


type Command = (
    CashIn
    | CashOut
    | Transfer
    | Fx
    | Buy
    | Sell
    | Interest
    | Dividend
    | Fee
    | TaxWithheld
    | Restrict
    | Release
)


@dataclass(frozen=True, slots=True)
class ImportSource:
    """The import a record comes from. A record without one is entered by hand.
    ``document_date`` is the date of the document, if it states one."""

    import_job_id: UUID
    document_date: date | None = None


@dataclass(frozen=True, slots=True)
class RecordSnapshot:
    """An observed end-of-day balance of one account's asset, its whole holding in
    ``quantity``, with the breakdown its source states, if any.

    A correction names the snapshot it supersedes and why. With
    ``adopt_as_opening``, an opening earlier than the current one takes its place,
    and the current one becomes a checkpoint
    (docs/accounting.md#adopting-an-earlier-opening-backfill).
    """

    account_id: UUID
    asset_id: UUID
    observed_on: date
    quantity: Decimal
    purpose: Literal["opening", "statement"]
    source: str
    available: Decimal | None = None
    blocked: Decimal | None = None
    restricted: Decimal | None = None
    in_transit: Decimal | None = None
    document_date: date | None = None
    supersedes_id: UUID | None = None
    reason: str | None = None
    adopt_as_opening: bool = False

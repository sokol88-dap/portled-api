"""One command per operation type, with resolved IDs (docs/accounting.md#operation-variants)."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID


@dataclass(frozen=True, slots=True)
class ItemisedFee:
    """No ``booked_on``: the fee is booked on its operation's default date."""

    account_id: UUID
    asset_id: UUID
    quantity: Decimal
    booked_on: date | None = None


@dataclass(frozen=True, slots=True)
class LotPortion:
    lot_id: UUID
    quantity: Decimal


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
    account_id: UUID
    asset_id: UUID
    quantity: Decimal
    booked_on: date


@dataclass(frozen=True, slots=True)
class CashOut:
    account_id: UUID
    asset_id: UUID
    quantity: Decimal
    booked_on: date


@dataclass(frozen=True, slots=True)
class Transfer:
    """No ``received_on``: the receipt is unknown, and the units stay in transit."""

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
    debit: FxLeg
    credit: FxLeg
    fees: tuple[ItemisedFee, ...] = ()


@dataclass(frozen=True, slots=True)
class Buy:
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
    account_id: UUID
    asset_id: UUID
    net_amount: Decimal
    booked_on: date
    components: IncomeComponents = IncomeComponents()


@dataclass(frozen=True, slots=True)
class Dividend:
    account_id: UUID
    asset_id: UUID
    net_amount: Decimal
    booked_on: date
    components: IncomeComponents = IncomeComponents()


@dataclass(frozen=True, slots=True)
class Fee:
    account_id: UUID
    asset_id: UUID
    amount: Decimal
    booked_on: date


@dataclass(frozen=True, slots=True)
class TaxWithheld:
    account_id: UUID
    asset_id: UUID
    amount: Decimal
    booked_on: date


@dataclass(frozen=True, slots=True)
class Restrict:
    account_id: UUID
    asset_id: UUID
    quantity: Decimal
    on: date


@dataclass(frozen=True, slots=True)
class Release:
    account_id: UUID
    asset_id: UUID
    quantity: Decimal
    on: date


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

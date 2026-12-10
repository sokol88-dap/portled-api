"""Wire models of the operations endpoints (docs/api.md#ledger-and-portfolio).

Each request variant turns into the core command of its ``type``.
"""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from src.api.pagination import DEFAULT_LIMIT, MAX_LIMIT
from src.api.schemas import (
    AccountHolder,
    CurrencyCode,
    Date,
    DecimalStr,
    RequestModel,
)
from src.ledger.core import commands
from src.ledger.core.commands import OperationType
from src.ledger.core.movements import Bucket, ComponentKind, Role


class ItemisedFee(RequestModel):
    """A fee the statement itemises, booked on ``booked_on``, or by default on
    the operation's own date."""

    account_id: UUID
    asset_id: UUID
    quantity: DecimalStr
    booked_on: Date | None = None

    def fee(self) -> commands.ItemisedFee:
        return commands.ItemisedFee(**self.model_dump())


def _fees(fees: list[ItemisedFee]) -> tuple[commands.ItemisedFee, ...]:
    return tuple(fee.fee() for fee in fees)


class _Cash(RequestModel):
    account_id: UUID
    asset_id: UUID | None = None
    currency: CurrencyCode | None = None
    quantity: DecimalStr
    booked_on: Date


class CashInRequest(_Cash):
    """Cash into one account, in ``asset_id``, or in the owner's fiat asset of
    ``currency``."""

    type: Literal["cash_in"]

    def command(self, asset_id: UUID) -> commands.CashIn:
        return commands.CashIn(self.account_id, asset_id, self.quantity, self.booked_on)


class CashOutRequest(_Cash):
    """Cash out of one account, in ``asset_id``, or in the owner's fiat asset of
    ``currency``."""

    type: Literal["cash_out"]

    def command(self, asset_id: UUID) -> commands.CashOut:
        return commands.CashOut(
            self.account_id, asset_id, self.quantity, self.booked_on
        )


class TransferRequest(RequestModel):
    """Units moved between two of the owner's accounts. Without ``received_on``,
    or received on a later day, they wait in transit."""

    type: Literal["transfer"]
    from_account_id: UUID
    to_account_id: UUID
    asset_id: UUID
    quantity: DecimalStr
    sent_on: Date
    received_on: Date | None = None
    fees: list[ItemisedFee] = Field(default_factory=list[ItemisedFee])

    def command(self) -> commands.Transfer:
        return commands.Transfer(
            from_account_id=self.from_account_id,
            to_account_id=self.to_account_id,
            asset_id=self.asset_id,
            quantity=self.quantity,
            sent_on=self.sent_on,
            received_on=self.received_on,
            fees=_fees(self.fees),
        )


class FxLeg(RequestModel):
    account_id: UUID
    asset_id: UUID
    amount: DecimalStr
    booked_on: Date

    def leg(self) -> commands.FxLeg:
        return commands.FxLeg(**self.model_dump())


class FxRequest(RequestModel):
    """A conversion, with each side as its account booked it."""

    type: Literal["fx"]
    debit: FxLeg
    credit: FxLeg
    fees: list[ItemisedFee] = Field(default_factory=list[ItemisedFee])

    def command(self) -> commands.Fx:
        return commands.Fx(self.debit.leg(), self.credit.leg(), _fees(self.fees))


class DisclosedAmount(RequestModel):
    asset_id: UUID
    amount: DecimalStr
    account_id: UUID | None = None

    def disclosed(self) -> commands.DisclosedAmount:
        return commands.DisclosedAmount(**self.model_dump())


class IncomeComponents(RequestModel):
    """What the statement discloses of the net amount. None of it is posted."""

    gross: DisclosedAmount | None = None
    withholding: list[DisclosedAmount] = Field(default_factory=list[DisclosedAmount])
    fees: list[DisclosedAmount] = Field(default_factory=list[DisclosedAmount])

    def components(self) -> commands.IncomeComponents:
        return commands.IncomeComponents(
            gross=None if self.gross is None else self.gross.disclosed(),
            withholding=tuple(amount.disclosed() for amount in self.withholding),
            fees=tuple(amount.disclosed() for amount in self.fees),
        )


class _Income(RequestModel):
    """The net amount credited, posted once, with the parts it nets."""

    account_id: UUID
    asset_id: UUID
    net_amount: DecimalStr
    booked_on: Date
    components: IncomeComponents = Field(default_factory=IncomeComponents)


class InterestRequest(_Income):
    """Interest credited."""

    type: Literal["interest"]

    def command(self) -> commands.Interest:
        return commands.Interest(
            self.account_id,
            self.asset_id,
            self.net_amount,
            self.booked_on,
            self.components.components(),
        )


class DividendRequest(_Income):
    """A dividend credited."""

    type: Literal["dividend"]

    def command(self) -> commands.Dividend:
        return commands.Dividend(
            self.account_id,
            self.asset_id,
            self.net_amount,
            self.booked_on,
            self.components.components(),
        )


class _Charge(RequestModel):
    """A debit booked on its own."""

    account_id: UUID
    asset_id: UUID
    amount: DecimalStr
    booked_on: Date


class FeeRequest(_Charge):
    """A fee debited."""

    type: Literal["fee"]

    def command(self) -> commands.Fee:
        return commands.Fee(self.account_id, self.asset_id, self.amount, self.booked_on)


class TaxWithheldRequest(_Charge):
    """Tax withheld and debited."""

    type: Literal["tax_withheld"]

    def command(self) -> commands.TaxWithheld:
        return commands.TaxWithheld(
            self.account_id, self.asset_id, self.amount, self.booked_on
        )


type CashRequest = CashInRequest | CashOutRequest

OperationRequest = Annotated[
    CashInRequest
    | CashOutRequest
    | TransferRequest
    | FxRequest
    | InterestRequest
    | DividendRequest
    | FeeRequest
    | TaxWithheldRequest,
    Field(discriminator="type"),
]


class OperationFilters(RequestModel):
    """The query string of the operation list. A filter left out matches every
    operation. An account or an asset matches through the operation's legs, so
    an account lists the transfers it sent and those it received. The dates
    bound ``occurred_on``, and both count."""

    account_id: UUID | None = None
    asset_id: UUID | None = None
    lot_id: UUID | None = None
    type: OperationType | None = None
    from_date: Date | None = None
    to_date: Date | None = None
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)
    cursor: str | None = None


class TransitHolder(BaseModel):
    """The transfer's own holder of the units it has sent and not yet delivered."""

    model_config = ConfigDict(from_attributes=True)

    kind: Literal["transit"] = "transit"
    operation_id: UUID


class LegComponent(BaseModel):
    """A part of the amount its leg nets, as the statement disclosed it."""

    model_config = ConfigDict(from_attributes=True)

    kind: ComponentKind
    asset_id: UUID
    amount: DecimalStr
    account_id: UUID | None


class Leg(BaseModel):
    """A signed quantity of one asset at one holder, booked on ``effective_on``."""

    model_config = ConfigDict(from_attributes=True)

    leg_no: int
    holder: Annotated[AccountHolder | TransitHolder, Field(discriminator="kind")]
    asset_id: UUID
    bucket: Bucket
    quantity: DecimalStr
    effective_on: Date
    role: Role
    components: list[LegComponent]


class Operation(BaseModel):
    """An operation as its current revision states it. It sorts on
    ``occurred_on``, the date of its earliest leg."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    type: OperationType
    status: Literal["active", "voided"]
    revision: int
    occurred_on: Date
    movements: list[Leg]

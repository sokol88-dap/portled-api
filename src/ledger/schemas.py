"""Wire models of the operations endpoints (docs/api.md#ledger-and-portfolio).

Each request variant turns into the core command of its ``type``. One that names
cash lists where it does (``named_assets``), and its command takes the owner's
fiat assets by currency, once the service has made them. ``facts_of`` turns a
command back into its request, for an operation's ``facts``.
"""

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from src.api.pagination import DEFAULT_LIMIT, MAX_LIMIT
from src.api.schemas import (
    CashCurrency,
    CurrencyCode,
    Date,
    DecimalStr,
    Holder,
    Reconciliation,
    RequestModel,
    Text,
    TotalStr,
)
from src.catalog.core.named_assets import (
    AssetOrCurrency,
    NamedAsset,
    named_asset,
    resolved_asset,
)
from src.common.ordering import SortOrder
from src.ledger.core import commands
from src.ledger.core.balances import HistoryStatus
from src.ledger.core.commands import Command, OperationType
from src.ledger.core.corrections import RevisionKind
from src.ledger.core.movements import Bucket, ComponentKind, LotBasis, LotStatus, Role


class LotPortion(RequestModel):
    """Units of the lot ``lot_id`` among those the operation moves."""

    lot_id: UUID
    quantity: DecimalStr

    def portion(self) -> commands.LotPortion:
        return commands.LotPortion(self.lot_id, self.quantity)


def _lots(lots: list[LotPortion]) -> tuple[commands.LotPortion, ...]:
    return tuple(portion.portion() for portion in lots)


class ItemisedFee(RequestModel):
    """A fee the statement itemises, booked on ``booked_on``, or by default on
    the operation's own date. It is in ``asset_id``, or in the owner's fiat asset
    of ``currency``. ``lots`` names the lots a fee in a security or a coin is paid
    from; without it, the only lot there that could pay it."""

    account_id: UUID
    asset_id: UUID | None = None
    currency: CashCurrency = None
    quantity: DecimalStr
    booked_on: Date | None = None
    # Left out of the dump while empty, as a transfer's lots are (ADR-0013).
    lots: list[LotPortion] = Field(
        default_factory=list[LotPortion], exclude_if=lambda lots: not lots
    )

    def fee(self, fiat: Mapping[str, UUID]) -> commands.ItemisedFee:
        return commands.ItemisedFee(
            self.account_id,
            resolved_asset(self, fiat),
            self.quantity,
            self.booked_on,
            _lots(self.lots),
        )


def _fees(
    fees: list[ItemisedFee], fiat: Mapping[str, UUID]
) -> tuple[commands.ItemisedFee, ...]:
    return tuple(fee.fee(fiat) for fee in fees)


def _named_in(parts: Iterable[AssetOrCurrency], place: str) -> list[NamedAsset]:
    """The parts of the list at ``place``, each named by its index."""
    return [named_asset(part, f"{place}.{index}.") for index, part in enumerate(parts)]


class _Cash(RequestModel):
    account_id: UUID
    asset_id: UUID | None = None
    # In the dump even while empty: every key stored so far has it (ADR-0013).
    currency: CurrencyCode | None = None
    quantity: DecimalStr
    booked_on: Date

    def named_assets(self) -> list[NamedAsset]:
        return [named_asset(self)]


class CashInRequest(_Cash):
    """Cash into one account, in ``asset_id``, or in the owner's fiat asset of
    ``currency``."""

    type: Literal["cash_in"]

    def command(self, fiat: Mapping[str, UUID]) -> commands.CashIn:
        return commands.CashIn(
            self.account_id,
            resolved_asset(self, fiat),
            self.quantity,
            self.booked_on,
        )


class CashOutRequest(_Cash):
    """Cash out of one account, in ``asset_id``, or in the owner's fiat asset of
    ``currency``."""

    type: Literal["cash_out"]

    def command(self, fiat: Mapping[str, UUID]) -> commands.CashOut:
        return commands.CashOut(
            self.account_id,
            resolved_asset(self, fiat),
            self.quantity,
            self.booked_on,
        )


class TransferRequest(RequestModel):
    """Units moved between two of the owner's accounts. Without ``received_on``,
    or received on a later day, they wait in transit. ``lots`` names the lots
    they come from; without it, the only lot at the sender that could be theirs."""

    type: Literal["transfer"]
    from_account_id: UUID
    to_account_id: UUID
    asset_id: UUID
    quantity: DecimalStr
    sent_on: Date
    received_on: Date | None = None
    # Left out of the dump while empty: a transfer's idempotency fingerprint then
    # stays the one its key stored before transfers took lots (ADR-0013).
    lots: list[LotPortion] = Field(
        default_factory=list[LotPortion], exclude_if=lambda lots: not lots
    )
    fees: list[ItemisedFee] = Field(default_factory=list[ItemisedFee])

    def named_assets(self) -> list[NamedAsset]:
        """Its fees'. The units it moves are held already, so they have an asset."""
        return _named_in(self.fees, "fees")

    def command(self, fiat: Mapping[str, UUID]) -> commands.Transfer:
        return commands.Transfer(
            from_account_id=self.from_account_id,
            to_account_id=self.to_account_id,
            asset_id=self.asset_id,
            quantity=self.quantity,
            sent_on=self.sent_on,
            received_on=self.received_on,
            lots=_lots(self.lots),
            fees=_fees(self.fees, fiat),
        )


class BuyRequest(RequestModel):
    """Units bought into a custody account and paid from a cash account. The
    units arrive on ``trade_on``, which opens a lot costing ``trade_amount``. The
    cash and fees leave on ``settle_on``, or else on ``trade_on``."""

    type: Literal["buy"]
    custody_account_id: UUID
    asset_id: UUID
    units: DecimalStr
    cash_account_id: UUID
    trade_amount: DecimalStr
    trade_currency: CurrencyCode
    trade_on: Date
    settle_on: Date | None = None
    fees: list[ItemisedFee] = Field(default_factory=list[ItemisedFee])

    def named_assets(self) -> list[NamedAsset]:
        return [
            NamedAsset(None, self.trade_currency, currency_field="trade_currency"),
            *_named_in(self.fees, "fees"),
        ]

    def command(self, fiat: Mapping[str, UUID]) -> commands.Buy:
        return commands.Buy(
            custody_account_id=self.custody_account_id,
            asset_id=self.asset_id,
            units=self.units,
            cash_account_id=self.cash_account_id,
            trade_currency=commands.FiatAsset(
                fiat[self.trade_currency], self.trade_currency
            ),
            trade_amount=self.trade_amount,
            trade_on=self.trade_on,
            settle_on=self.settle_on,
            fees=_fees(self.fees, fiat),
        )


class SellRequest(RequestModel):
    """Units sold from a custody account, the proceeds credited to a cash account.
    The units leave on ``trade_on``. The cash arrives, and fees leave, on
    ``settle_on``, or else on ``trade_on``. ``lots`` names the lots the units
    come from; without it, the only lot in custody that could be theirs."""

    type: Literal["sell"]
    custody_account_id: UUID
    asset_id: UUID
    units: DecimalStr
    cash_account_id: UUID
    proceeds: DecimalStr
    currency: CurrencyCode
    trade_on: Date
    settle_on: Date | None = None
    lots: list[LotPortion] = Field(default_factory=list[LotPortion])
    fees: list[ItemisedFee] = Field(default_factory=list[ItemisedFee])

    def named_assets(self) -> list[NamedAsset]:
        return [NamedAsset(None, self.currency), *_named_in(self.fees, "fees")]

    def command(self, fiat: Mapping[str, UUID]) -> commands.Sell:
        return commands.Sell(
            custody_account_id=self.custody_account_id,
            asset_id=self.asset_id,
            units=self.units,
            cash_account_id=self.cash_account_id,
            cash_asset_id=fiat[self.currency],
            proceeds=self.proceeds,
            trade_on=self.trade_on,
            settle_on=self.settle_on,
            lots=_lots(self.lots),
            fees=_fees(self.fees, fiat),
        )


class FxLeg(RequestModel):
    account_id: UUID
    asset_id: UUID | None = None
    currency: CashCurrency = None
    amount: DecimalStr
    booked_on: Date

    def leg(self, fiat: Mapping[str, UUID]) -> commands.FxLeg:
        return commands.FxLeg(
            account_id=self.account_id,
            asset_id=resolved_asset(self, fiat),
            amount=self.amount,
            booked_on=self.booked_on,
        )


class FxRequest(RequestModel):
    """A conversion, with each side as its account booked it, in ``asset_id`` or in
    the owner's fiat asset of ``currency``."""

    type: Literal["fx"]
    debit: FxLeg
    credit: FxLeg
    fees: list[ItemisedFee] = Field(default_factory=list[ItemisedFee])

    def named_assets(self) -> list[NamedAsset]:
        return [
            named_asset(self.debit, "debit."),
            named_asset(self.credit, "credit."),
            *_named_in(self.fees, "fees"),
        ]

    def command(self, fiat: Mapping[str, UUID]) -> commands.Fx:
        return commands.Fx(
            self.debit.leg(fiat), self.credit.leg(fiat), _fees(self.fees, fiat)
        )


class DisclosedAmount(RequestModel):
    asset_id: UUID | None = None
    currency: CashCurrency = None
    amount: DecimalStr
    account_id: UUID | None = None

    def disclosed(self, fiat: Mapping[str, UUID]) -> commands.DisclosedAmount:
        return commands.DisclosedAmount(
            asset_id=resolved_asset(self, fiat),
            amount=self.amount,
            account_id=self.account_id,
        )


class IncomeComponents(RequestModel):
    """What the statement discloses of the net amount, each part in ``asset_id`` or in
    the owner's fiat asset of ``currency``. None of it is posted."""

    gross: DisclosedAmount | None = None
    withholding: list[DisclosedAmount] = Field(default_factory=list[DisclosedAmount])
    fees: list[DisclosedAmount] = Field(default_factory=list[DisclosedAmount])

    def named_assets(self) -> list[NamedAsset]:
        gross = [] if self.gross is None else [self.gross]
        return [
            *(named_asset(amount, "components.gross.") for amount in gross),
            *_named_in(self.withholding, "components.withholding"),
            *_named_in(self.fees, "components.fees"),
        ]

    def components(self, fiat: Mapping[str, UUID]) -> commands.IncomeComponents:
        return commands.IncomeComponents(
            gross=None if self.gross is None else self.gross.disclosed(fiat),
            withholding=tuple(amount.disclosed(fiat) for amount in self.withholding),
            fees=tuple(amount.disclosed(fiat) for amount in self.fees),
        )


class _Income(RequestModel):
    """The net amount credited, posted once, with the parts it nets."""

    account_id: UUID
    asset_id: UUID | None = None
    currency: CashCurrency = None
    net_amount: DecimalStr
    booked_on: Date
    components: IncomeComponents = Field(default_factory=IncomeComponents)
    # The asset the income is paid on, such as a dividend's share. Left out of the
    # dump while empty, so a key stored before it existed still matches (ADR-0013).
    related_asset_id: UUID | None = Field(
        default=None, exclude_if=lambda related: related is None
    )

    def named_assets(self) -> list[NamedAsset]:
        return [named_asset(self), *self.components.named_assets()]


class InterestRequest(_Income):
    """Interest credited in ``asset_id``, or in the owner's fiat asset of
    ``currency``."""

    type: Literal["interest"]

    def command(self, fiat: Mapping[str, UUID]) -> commands.Interest:
        return commands.Interest(
            self.account_id,
            resolved_asset(self, fiat),
            self.net_amount,
            self.booked_on,
            self.components.components(fiat),
            self.related_asset_id,
        )


class DividendRequest(_Income):
    """A dividend credited in ``asset_id``, or in the owner's fiat asset of
    ``currency``."""

    type: Literal["dividend"]

    def command(self, fiat: Mapping[str, UUID]) -> commands.Dividend:
        return commands.Dividend(
            self.account_id,
            resolved_asset(self, fiat),
            self.net_amount,
            self.booked_on,
            self.components.components(fiat),
            self.related_asset_id,
        )


class _Charge(RequestModel):
    """A debit booked on its own."""

    account_id: UUID
    asset_id: UUID | None = None
    currency: CashCurrency = None
    amount: DecimalStr
    booked_on: Date
    # The operation whose disclosed fee or withholding this books. Left out of the
    # dump while empty, so a key stored before it existed still matches (ADR-0013).
    related_operation_id: UUID | None = Field(
        default=None, exclude_if=lambda related: related is None
    )

    def named_assets(self) -> list[NamedAsset]:
        return [named_asset(self)]


class FeeRequest(_Charge):
    """A fee debited in ``asset_id``, or in the owner's fiat asset of
    ``currency``."""

    type: Literal["fee"]

    def command(self, fiat: Mapping[str, UUID]) -> commands.Fee:
        return commands.Fee(
            self.account_id,
            resolved_asset(self, fiat),
            self.amount,
            self.booked_on,
            self.related_operation_id,
        )


class TaxWithheldRequest(_Charge):
    """Tax withheld and debited in ``asset_id``, or in the owner's fiat asset of
    ``currency``."""

    type: Literal["tax_withheld"]

    def command(self, fiat: Mapping[str, UUID]) -> commands.TaxWithheld:
        return commands.TaxWithheld(
            self.account_id,
            resolved_asset(self, fiat),
            self.amount,
            self.booked_on,
            self.related_operation_id,
        )


class _Restriction(RequestModel):
    account_id: UUID
    asset_id: UUID
    quantity: DecimalStr
    on: Date
    evidence: Text


class RestrictRequest(_Restriction):
    """Units at an account blocked from ``on``: still held, but not available.
    ``evidence`` says what blocks them, such as the statement that reports it."""

    type: Literal["restrict"]

    def command(self) -> commands.Restrict:
        return commands.Restrict(
            self.account_id, self.asset_id, self.quantity, self.on, self.evidence
        )


class ReleaseRequest(_Restriction):
    """Blocked units at an account available again from ``on``. ``evidence`` says
    what releases them."""

    type: Literal["release"]

    def command(self) -> commands.Release:
        return commands.Release(
            self.account_id, self.asset_id, self.quantity, self.on, self.evidence
        )


OperationRequest = Annotated[
    CashInRequest
    | CashOutRequest
    | TransferRequest
    | FxRequest
    | BuyRequest
    | SellRequest
    | InterestRequest
    | DividendRequest
    | FeeRequest
    | TaxWithheldRequest
    | RestrictRequest
    | ReleaseRequest,
    Field(discriminator="type"),
]


def facts_of(command: Command, cash_currency: str | None) -> OperationRequest:
    """The request that states what ``command`` does: the way back from the request
    models' own ``command``. Cash is named by its asset, but a trade's by its
    currency. ``cash_currency`` is a sell's, whose command names only the asset.

    A command without a case here fails the type checks.
    """
    match command:
        case commands.CashIn():
            return CashInRequest(
                type="cash_in",
                account_id=command.account_id,
                asset_id=command.asset_id,
                quantity=command.quantity,
                booked_on=command.booked_on,
            )
        case commands.CashOut():
            return CashOutRequest(
                type="cash_out",
                account_id=command.account_id,
                asset_id=command.asset_id,
                quantity=command.quantity,
                booked_on=command.booked_on,
            )
        case commands.Transfer():
            return TransferRequest(
                type="transfer",
                from_account_id=command.from_account_id,
                to_account_id=command.to_account_id,
                asset_id=command.asset_id,
                quantity=command.quantity,
                sent_on=command.sent_on,
                received_on=command.received_on,
                lots=_lots_of(command.lots),
                fees=_fees_of(command.fees),
            )
        case commands.Fx():
            return FxRequest(
                type="fx",
                debit=_leg_of(command.debit),
                credit=_leg_of(command.credit),
                fees=_fees_of(command.fees),
            )
        case commands.Buy():
            return BuyRequest(
                type="buy",
                custody_account_id=command.custody_account_id,
                asset_id=command.asset_id,
                units=command.units,
                cash_account_id=command.cash_account_id,
                trade_amount=command.trade_amount,
                trade_currency=command.trade_currency.fiat_code,
                trade_on=command.trade_on,
                settle_on=command.settle_on,
                fees=_fees_of(command.fees),
            )
        case commands.Sell():
            # Both a request and an import sell for a fiat asset.
            assert cash_currency is not None
            return SellRequest(
                type="sell",
                custody_account_id=command.custody_account_id,
                asset_id=command.asset_id,
                units=command.units,
                cash_account_id=command.cash_account_id,
                proceeds=command.proceeds,
                currency=cash_currency,
                trade_on=command.trade_on,
                settle_on=command.settle_on,
                lots=_lots_of(command.lots),
                fees=_fees_of(command.fees),
            )
        case commands.Interest():
            return InterestRequest(
                type="interest",
                account_id=command.account_id,
                asset_id=command.asset_id,
                net_amount=command.net_amount,
                booked_on=command.booked_on,
                components=_components_of(command.components),
                related_asset_id=command.related_asset_id,
            )
        case commands.Dividend():
            return DividendRequest(
                type="dividend",
                account_id=command.account_id,
                asset_id=command.asset_id,
                net_amount=command.net_amount,
                booked_on=command.booked_on,
                components=_components_of(command.components),
                related_asset_id=command.related_asset_id,
            )
        case commands.Fee():
            return FeeRequest(
                type="fee",
                account_id=command.account_id,
                asset_id=command.asset_id,
                amount=command.amount,
                booked_on=command.booked_on,
                related_operation_id=command.related_operation_id,
            )
        case commands.TaxWithheld():
            return TaxWithheldRequest(
                type="tax_withheld",
                account_id=command.account_id,
                asset_id=command.asset_id,
                amount=command.amount,
                booked_on=command.booked_on,
                related_operation_id=command.related_operation_id,
            )
        case commands.Restrict():
            return RestrictRequest(
                type="restrict",
                account_id=command.account_id,
                asset_id=command.asset_id,
                quantity=command.quantity,
                on=command.on,
                evidence=command.evidence,
            )
        case commands.Release():
            return ReleaseRequest(
                type="release",
                account_id=command.account_id,
                asset_id=command.asset_id,
                quantity=command.quantity,
                on=command.on,
                evidence=command.evidence,
            )


def _lots_of(portions: Iterable[commands.LotPortion]) -> list[LotPortion]:
    return [
        LotPortion(lot_id=portion.lot_id, quantity=portion.quantity)
        for portion in portions
    ]


def _fees_of(fees: Iterable[commands.ItemisedFee]) -> list[ItemisedFee]:
    return [
        ItemisedFee(
            account_id=fee.account_id,
            asset_id=fee.asset_id,
            quantity=fee.quantity,
            booked_on=fee.booked_on,
            lots=_lots_of(fee.lots),
        )
        for fee in fees
    ]


def _leg_of(leg: commands.FxLeg) -> FxLeg:
    return FxLeg(
        account_id=leg.account_id,
        asset_id=leg.asset_id,
        amount=leg.amount,
        booked_on=leg.booked_on,
    )


def _components_of(components: commands.IncomeComponents) -> IncomeComponents:
    gross = components.gross
    return IncomeComponents(
        gross=None if gross is None else _disclosed_of(gross),
        withholding=[_disclosed_of(amount) for amount in components.withholding],
        fees=[_disclosed_of(amount) for amount in components.fees],
    )


def _disclosed_of(disclosed: commands.DisclosedAmount) -> DisclosedAmount:
    return DisclosedAmount(
        asset_id=disclosed.asset_id,
        amount=disclosed.amount,
        account_id=disclosed.account_id,
    )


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
    include_voided: bool = Field(
        default=False,
        description="With true, account_id, asset_id and lot_id also match a voided"
        " operation, by the legs it had before it was voided. Without one of the"
        " three it changes nothing: the list then has the voided operations anyway.",
    )
    order: SortOrder = Field(
        default="asc",
        description="By occurred_on, then ID, both ascending or both descending."
        " A cursor goes on only in the order it was given in.",
    )
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)
    cursor: str | None = None


class LegComponent(BaseModel):
    """A part of the amount its leg nets, as the statement disclosed it."""

    model_config = ConfigDict(from_attributes=True)

    kind: ComponentKind
    asset_id: UUID
    amount: DecimalStr
    account_id: UUID | None


class LegLot(BaseModel):
    """A portion of a lot the leg carries, signed like the leg. ``basis`` says how
    it was found: named in the command, or the only lot that could hold it."""

    model_config = ConfigDict(from_attributes=True)

    lot_id: UUID
    quantity: DecimalStr
    basis: LotBasis


class Leg(BaseModel):
    """A signed quantity of one asset at one holder, booked on ``effective_on``.
    ``lot_status`` is ``unresolved`` when some of its units have no lot named. A
    reply an ``Idempotency-Key`` replays from before lots existed has neither
    ``lots`` nor ``lot_status``."""

    model_config = ConfigDict(from_attributes=True)

    leg_no: int
    holder: Holder
    asset_id: UUID
    bucket: Bucket
    quantity: DecimalStr
    effective_on: Date
    role: Role
    components: list[LegComponent]
    lots: list[LegLot] = Field(default_factory=list[LegLot])
    lot_status: LotStatus | None = None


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


class Revision(BaseModel):
    """One version of the operation's facts, never changed once recorded. The
    original states them first. Each correction states them anew, or voids them,
    and says why in ``reason``. ``payload`` holds the facts as they were recorded,
    with every reference resolved, such as a currency to its fiat asset. A void's
    is empty."""

    model_config = ConfigDict(from_attributes=True)

    revision: int
    kind: RevisionKind
    type: OperationType
    reason: str | None
    recorded_at: datetime
    payload: dict[str, JsonValue]


class RecordEvidence(BaseModel):
    """What one fragment of an imported document says of the record: the fields it
    supports, its text, and where it stands. ``file_url`` is the import's original
    file, to open the fragment in."""

    import_id: UUID
    fields: list[str]
    excerpt: str
    locator: str
    page: int | None
    bbox: dict[str, str] | None
    sheet: str | None
    cell_range: str | None
    row_start: int | None
    row_end: int | None
    file_url: str


class OperationDetail(Operation):
    """An operation as its current revision states it, every revision it has had,
    the original first, and the evidence of the imports that posted it or were
    linked to it. A reply an ``Idempotency-Key`` replays from before imports were
    committed has no ``evidence``."""

    revisions: list[Revision]
    evidence: list[RecordEvidence] = Field(default_factory=list[RecordEvidence])
    # Optional in the contract only (api.openapi.publish_facts_as_optional).
    facts: OperationRequest = Field(
        description="The operation in the form that POST /operations takes, to send"
        " back as a correction's replace with what should change. A voided"
        " operation has the facts it stated last. A reply that an Idempotency-Key"
        " replays from before this field existed has none."
    )


class CorrectionRequest(RequestModel):
    """A new revision of an operation, written against ``expected_revision``, its
    current one. ``replace`` is the whole operation as it should be, or ``void:
    true`` voids it. ``reason`` says why."""

    expected_revision: int = Field(ge=1)
    reason: Text
    replace: OperationRequest | None = None
    void: Literal[True] | None = None


class Balance(BaseModel):
    """``quantity`` is ``null`` before the holding's history starts."""

    model_config = ConfigDict(from_attributes=True)

    quantity: TotalStr | None
    history_status: HistoryStatus


class BalanceChange(BaseModel):
    """An account's asset that the old or the new revision has legs at: its whole
    holding once every leg is counted, before the correction and after it."""

    model_config = ConfigDict(from_attributes=True)

    account_id: UUID
    asset_id: UUID
    before: Balance
    after: Balance


class Correction(BaseModel):
    """The operation as corrected, with its revisions, and the balances the
    correction changes at ledger-mode accounts."""

    operation: OperationDetail
    balances: list[BalanceChange]


type SnapshotPurpose = Literal["opening", "statement"]


class SnapshotRequest(RequestModel):
    """An end-of-day balance of one account's asset, as ``source`` states it. The
    asset is ``asset_id``, or the owner's fiat asset of ``currency``.

    ``quantity`` is the whole holding, with the breakdown the source gives, if any.
    An ``opening`` anchors the balance, and a ``statement`` is a checkpoint
    against it. A correction names the snapshot it supersedes and gives a
    ``reason``. ``adopt_as_opening`` makes an opening earlier than the current one
    the anchor, and the current one a checkpoint."""

    account_id: UUID
    asset_id: UUID | None = None
    currency: CashCurrency = None
    observed_on: Date
    quantity: DecimalStr
    available: DecimalStr | None = None
    blocked: DecimalStr | None = None
    restricted: DecimalStr | None = None
    in_transit: DecimalStr | None = None
    purpose: SnapshotPurpose
    document_date: Date | None = None
    source: Text
    supersedes_id: UUID | None = None
    reason: Text | None = None
    adopt_as_opening: bool = False

    def named_assets(self) -> list[NamedAsset]:
        return [named_asset(self)]

    def record(self, fiat: Mapping[str, UUID]) -> commands.RecordSnapshot:
        return commands.RecordSnapshot(
            self.account_id,
            resolved_asset(self, fiat),
            self.observed_on,
            self.quantity,
            self.purpose,
            self.source,
            available=self.available,
            blocked=self.blocked,
            restricted=self.restricted,
            in_transit=self.in_transit,
            document_date=self.document_date,
            supersedes_id=self.supersedes_id,
            reason=self.reason,
            adopt_as_opening=self.adopt_as_opening,
        )


class SnapshotFilters(RequestModel):
    """The query string of the snapshot list. A filter left out matches every
    snapshot; ``date`` matches the day a snapshot was observed on."""

    account_id: UUID | None = None
    asset_id: UUID | None = None
    date: Date | None = None
    purpose: SnapshotPurpose | None = None


class BalanceSnapshot(BaseModel):
    """An observation as it was recorded. It is ``active`` until another one
    supersedes it. An active statement at a ledger-mode account carries its
    ``reconciliation``; every other snapshot has none. ``evidence`` is that of the
    imports that recorded it or were linked to it."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    account_id: UUID
    asset_id: UUID
    observed_on: Date
    quantity: DecimalStr
    available: DecimalStr | None
    blocked: DecimalStr | None
    restricted: DecimalStr | None
    in_transit: DecimalStr | None
    purpose: SnapshotPurpose
    document_date: Date | None
    source: str
    supersedes_id: UUID | None
    reason: str | None
    active: bool
    reconciliation: Reconciliation | None
    evidence: list[RecordEvidence]

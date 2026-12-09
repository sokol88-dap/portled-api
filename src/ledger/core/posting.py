"""Posting plans: the legs, lots and components of each operation type.

Each type has its own ``plan_<type>`` (docs/accounting.md#operation-variants). A plan
refuses a command it can't post, naming every field at fault at once. Signs flip
with ``copy_negate``, which is exact in any context.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from uuid import UUID

from src.common.decimals import LEDGER_CONTEXT, is_storable
from src.common.errors import (
    DUPLICATE_LOT,
    LOTS_EXCEED_QUANTITY,
    NOT_POSITIVE,
    RECEIVED_BEFORE_SENT,
    SCALE_EXCEEDED,
    SETTLED_BEFORE_TRADED,
    InvalidFields,
)
from src.ledger.core.commands import (
    Buy,
    CashIn,
    CashOut,
    Command,
    DisclosedAmount,
    Dividend,
    Fee,
    Fx,
    IncomeComponents,
    Interest,
    ItemisedFee,
    LotPortion,
    Release,
    Restrict,
    Sell,
    TaxWithheld,
    Transfer,
)
from src.ledger.core.movements import (
    Bucket,
    Component,
    ComponentKind,
    LotAllocation,
    Movement,
    NewLot,
    Role,
)

# A field at fault, as ``(dotted path, reason)``.
type Refusal = tuple[str, str]


@dataclass(frozen=True, slots=True)
class PostingPlan:
    """The legs in order, ``leg_no`` being position + 1."""

    movements: tuple[Movement, ...]


def plan_cash_in(command: CashIn) -> PostingPlan:
    _refuse(_not_positive(("quantity", command.quantity)))
    return PostingPlan(
        (
            Movement(
                command.account_id,
                command.asset_id,
                command.quantity,
                command.booked_on,
                "cash_in",
            ),
        )
    )


def plan_cash_out(command: CashOut) -> PostingPlan:
    _refuse(_not_positive(("quantity", command.quantity)))
    return PostingPlan(
        (
            Movement(
                command.account_id,
                command.asset_id,
                command.quantity.copy_negate(),
                command.booked_on,
                "cash_out",
            ),
        )
    )


def plan_transfer(command: Transfer) -> PostingPlan:
    _refuse(
        _not_positive(("quantity", command.quantity)),
        _fee_refusals(command.fees),
        _out_of_order(
            "received_on", command.sent_on, command.received_on, RECEIVED_BEFORE_SENT
        ),
        _lot_refusals(command.lots, command.quantity),
    )
    return PostingPlan(
        (*_transfer_legs(command), *_fee_legs(command.fees, command.sent_on))
    )


def plan_fx(command: Fx) -> PostingPlan:
    """Both amounts as booked: a reference quote never replaces either (spec §4)."""
    debit, credit = command.debit, command.credit
    _refuse(
        _not_positive(("debit.amount", debit.amount), ("credit.amount", credit.amount)),
        _fee_refusals(command.fees),
    )
    return PostingPlan(
        (
            Movement(
                debit.account_id,
                debit.asset_id,
                debit.amount.copy_negate(),
                debit.booked_on,
                "fx_debit",
            ),
            Movement(
                credit.account_id,
                credit.asset_id,
                credit.amount,
                credit.booked_on,
                "fx_credit",
            ),
            *_fee_legs(command.fees, debit.booked_on),
        )
    )


def plan_buy(command: Buy) -> PostingPlan:
    """The units and the lot on the trade date; the cash leaves on settlement."""
    fee_amount = _lot_fee_amount(command)
    _refuse(
        _not_positive(("units", command.units), ("trade_amount", command.trade_amount)),
        _fee_refusals(command.fees),
        _out_of_order(
            "settle_on", command.trade_on, command.settle_on, SETTLED_BEFORE_TRADED
        ),
        _unstorable("fees", fee_amount),
    )
    settled_on = command.settle_on or command.trade_on
    lot = NewLot(
        acquired_on=command.trade_on,
        original_quantity=command.units,
        cost_amount=command.trade_amount,
        cost_currency=command.trade_currency.fiat_code,
        fee_amount=fee_amount,
    )
    return PostingPlan(
        (
            Movement(
                command.custody_account_id,
                command.asset_id,
                command.units,
                command.trade_on,
                "purchase",
                lots=(LotAllocation(lot, command.units, basis="explicit"),),
            ),
            Movement(
                command.cash_account_id,
                command.trade_currency.asset_id,
                command.trade_amount.copy_negate(),
                settled_on,
                "payment",
            ),
            *_fee_legs(command.fees, settled_on),
        )
    )


def plan_sell(command: Sell) -> PostingPlan:
    """The units leave on the trade date; the cash arrives on settlement."""
    _refuse(
        _not_positive(("units", command.units), ("proceeds", command.proceeds)),
        _fee_refusals(command.fees),
        _out_of_order(
            "settle_on", command.trade_on, command.settle_on, SETTLED_BEFORE_TRADED
        ),
        _lot_refusals(command.lots, command.units),
    )
    settled_on = command.settle_on or command.trade_on
    return PostingPlan(
        (
            Movement(
                command.custody_account_id,
                command.asset_id,
                command.units.copy_negate(),
                command.trade_on,
                "sale",
                lots=_lots_out(command.lots),
            ),
            Movement(
                command.cash_account_id,
                command.cash_asset_id,
                command.proceeds,
                settled_on,
                "proceeds",
            ),
            *_fee_legs(command.fees, settled_on),
        )
    )


def plan_interest(command: Interest) -> PostingPlan:
    return _income(command, "interest")


def plan_dividend(command: Dividend) -> PostingPlan:
    return _income(command, "dividend")


def plan_fee(command: Fee) -> PostingPlan:
    return _charge(command, "fee")


def plan_tax_withheld(command: TaxWithheld) -> PostingPlan:
    return _charge(command, "tax_withheld")


def plan_restrict(command: Restrict) -> PostingPlan:
    return _between_buckets(command, "available", "blocked", "restrict")


def plan_release(command: Release) -> PostingPlan:
    return _between_buckets(command, "blocked", "available", "release")


# Not Final: Pyright would then take the literal's own type, and refuse the call below.
PLANS: Mapping[type[Command], Callable[..., PostingPlan]] = {
    CashIn: plan_cash_in,
    CashOut: plan_cash_out,
    Transfer: plan_transfer,
    Fx: plan_fx,
    Buy: plan_buy,
    Sell: plan_sell,
    Interest: plan_interest,
    Dividend: plan_dividend,
    Fee: plan_fee,
    TaxWithheld: plan_tax_withheld,
    Restrict: plan_restrict,
    Release: plan_release,
}


def plan_operation(command: Command) -> PostingPlan:
    return PLANS[type(command)](command)


def _transfer_legs(command: Transfer) -> tuple[Movement, ...]:
    """Same day: account to account. Otherwise through transit until received."""
    asset_id, quantity = command.asset_id, command.quantity
    lots_in, lots_out = _lots_in(command.lots), _lots_out(command.lots)
    sent = Movement(
        command.from_account_id,
        asset_id,
        quantity.copy_negate(),
        command.sent_on,
        "transfer_out",
        lots=lots_out,
    )
    if command.received_on == command.sent_on:
        received = Movement(
            command.to_account_id,
            asset_id,
            quantity,
            command.sent_on,
            "transfer_in",
            lots=lots_in,
        )
        return (sent, received)
    dispatched = Movement(
        "transit",
        asset_id,
        quantity,
        command.sent_on,
        "transit_in",
        bucket="in_transit",
        lots=lots_in,
    )
    if command.received_on is None:
        return (sent, dispatched)
    return (
        sent,
        dispatched,
        Movement(
            "transit",
            asset_id,
            quantity.copy_negate(),
            command.received_on,
            "transit_out",
            bucket="in_transit",
            lots=lots_out,
        ),
        Movement(
            command.to_account_id,
            asset_id,
            quantity,
            command.received_on,
            "transfer_in",
            lots=lots_in,
        ),
    )


def _income(command: Interest | Dividend, role: Role) -> PostingPlan:
    """The net once, carrying the components it nets (spec §4)."""
    _refuse(_not_positive(("net_amount", command.net_amount)))
    return PostingPlan(
        (
            Movement(
                command.account_id,
                command.asset_id,
                command.net_amount,
                command.booked_on,
                role,
                components=_components(command.components),
            ),
        )
    )


def _components(disclosed: IncomeComponents) -> tuple[Component, ...]:
    gross = () if disclosed.gross is None else (disclosed.gross,)
    return (
        *(_component("gross", amount) for amount in gross),
        *(_component("withholding", amount) for amount in disclosed.withholding),
        *(_component("fee", amount) for amount in disclosed.fees),
    )


def _component(kind: ComponentKind, disclosed: DisclosedAmount) -> Component:
    return Component(
        kind=kind,
        asset_id=disclosed.asset_id,
        amount=disclosed.amount,
        account_id=disclosed.account_id,
    )


def _charge(command: Fee | TaxWithheld, role: Role) -> PostingPlan:
    _refuse(_not_positive(("amount", command.amount)))
    return PostingPlan(
        (
            Movement(
                command.account_id,
                command.asset_id,
                command.amount.copy_negate(),
                command.booked_on,
                role,
            ),
        )
    )


def _between_buckets(
    command: Restrict | Release, source: Bucket, target: Bucket, role: Role
) -> PostingPlan:
    _refuse(_not_positive(("quantity", command.quantity)))
    account_id, asset_id = command.account_id, command.asset_id
    quantity, on = command.quantity, command.on
    return PostingPlan(
        (
            Movement(
                account_id, asset_id, quantity.copy_negate(), on, role, bucket=source
            ),
            Movement(account_id, asset_id, quantity, on, role, bucket=target),
        )
    )


def _fee_legs(fees: tuple[ItemisedFee, ...], default_on: date) -> tuple[Movement, ...]:
    return tuple(
        Movement(
            fee.account_id,
            fee.asset_id,
            fee.quantity.copy_negate(),
            fee.booked_on or default_on,
            "fee",
        )
        for fee in fees
    )


def _lot_fee_amount(command: Buy) -> Decimal | None:
    """Unknown when a fee is in another asset: the sum would have no one currency."""
    if any(fee.asset_id != command.trade_currency.asset_id for fee in command.fees):
        return None
    with localcontext(LEDGER_CONTEXT):
        return sum((fee.quantity for fee in command.fees), Decimal(0))


def _lots_in(portions: tuple[LotPortion, ...]) -> tuple[LotAllocation, ...]:
    return tuple(
        LotAllocation(portion.lot_id, portion.quantity, basis="explicit")
        for portion in portions
    )


def _lots_out(portions: tuple[LotPortion, ...]) -> tuple[LotAllocation, ...]:
    return tuple(
        LotAllocation(portion.lot_id, portion.quantity.copy_negate(), basis="explicit")
        for portion in portions
    )


def _refuse(*checks: Iterable[Refusal]) -> None:
    refused = [refusal for check in checks for refusal in check]
    if refused:
        raise InvalidFields(*refused)


def _not_positive(*amounts: tuple[str, Decimal]) -> list[Refusal]:
    """A leg's sign comes from the plan, so every amount it posts is positive."""
    return [(path, NOT_POSITIVE) for path, amount in amounts if amount <= 0]


def _fee_refusals(fees: tuple[ItemisedFee, ...]) -> list[Refusal]:
    return _not_positive(
        *((f"fees.{index}.quantity", fee.quantity) for index, fee in enumerate(fees))
    )


def _unstorable(path: str, derived: Decimal | None) -> list[Refusal]:
    """A total the plan derives can need more digits than any input it adds up."""
    return [] if derived is None or is_storable(derived) else [(path, SCALE_EXCEEDED)]


def _out_of_order(
    path: str, earlier: date, later: date | None, reason: str
) -> list[Refusal]:
    return [(path, reason)] if later is not None and later < earlier else []


def _lot_refusals(portions: tuple[LotPortion, ...], moved: Decimal) -> list[Refusal]:
    """``lots[]`` may leave units unattributed (docs/accounting.md#lots-and-cost-lineage).

    The total is compared only when every quantity is positive: a negative portion
    would let it fit, and a negative ``moved`` is refused at its own field.
    """
    nonpositive = _not_positive(
        *(
            (f"lots.{index}.quantity", portion.quantity)
            for index, portion in enumerate(portions)
        )
    )
    refused = [*nonpositive, *_repeated_lots(portions)]
    if nonpositive or moved <= 0:
        return refused
    with localcontext(LEDGER_CONTEXT):
        named = sum((portion.quantity for portion in portions), Decimal(0))
    if named > moved:
        refused.append(("lots", LOTS_EXCEED_QUANTITY))
    return refused


def _repeated_lots(portions: tuple[LotPortion, ...]) -> list[Refusal]:
    seen: set[UUID] = set()
    refused: list[Refusal] = []
    for index, portion in enumerate(portions):
        if portion.lot_id in seen:
            refused.append((f"lots.{index}.lot_id", DUPLICATE_LOT))
        seen.add(portion.lot_id)
    return refused

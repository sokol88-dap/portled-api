"""Posting plans: the legs, lots and components of each operation type.

Each type has its own ``plan_<type>`` (docs/accounting.md#operation-variants). A plan
refuses a command it can't post, naming every field at fault at once. Signs flip
with ``copy_negate``, which is exact in any context.
"""

from collections.abc import (
    Callable,
    Collection,
    Hashable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, localcontext
from uuid import UUID

from src.common.decimals import LEDGER_CONTEXT, is_storable
from src.common.errors import (
    ACCOUNT_CLOSED,
    ACCOUNT_NOT_OPENED,
    DUPLICATE_LOT,
    FIAT_ASSET,
    LOTS_EXCEED_QUANTITY,
    NOT_POSITIVE,
    RECEIVED_BEFORE_SENT,
    SAME_ACCOUNT,
    SCALE_EXCEEDED,
    SETTLED_BEFORE_TRADED,
    InvalidField,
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
from src.ledger.core.lots import Attribution, HeldLeg, attribute_lots
from src.ledger.core.movements import (
    BETWEEN_BUCKETS,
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

# A transfer's units go on to the receiver on these legs, through transit or not.
_CARRYING_ON: frozenset[Role] = frozenset({"transit_in", "transit_out", "transfer_in"})
# The legs of a trade's units: cash is never traded, it is exchanged.
_TRADED: frozenset[Role] = frozenset({"purchase", "sale"})


@dataclass(frozen=True, slots=True)
class LotDraw:
    """Units a leg takes out of an account on ``on``, the lots its command names
    for them, and the positions of the legs that carry them
    (docs/accounting.md#lots-and-cost-lineage)."""

    account_id: UUID
    asset_id: UUID
    quantity: Decimal
    on: date
    lots: tuple[LotPortion, ...]
    legs: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class OpenedLot:
    """A lot a plan opens, named before it is written, in its leg's asset."""

    id: UUID
    asset_id: UUID
    lot: NewLot


@dataclass(frozen=True, slots=True)
class PostingPlan:
    """The legs in order, ``leg_no`` being position + 1."""

    movements: tuple[Movement, ...]

    @property
    def draws(self) -> tuple[LotDraw, ...]:
        """The units its legs take out of accounts, each drawing on the lots there.

        A move between buckets takes nothing out. A transfer's sending leg draws
        for its later legs too, which carry the same units on to the receiver.
        """
        return tuple(
            LotDraw(
                leg.holder,
                leg.asset_id,
                leg.quantity.copy_negate(),
                leg.effective_on,
                tuple(
                    LotPortion(allocation.lot, allocation.quantity.copy_negate())
                    for allocation in leg.lots
                    if isinstance(allocation.lot, UUID)
                ),
                (index, *self._carrying_on(leg)),
            )
            for index, leg in enumerate(self.movements)
            if leg.holder != "transit"
            and leg.quantity < 0
            and leg.role not in BETWEEN_BUCKETS
        )

    def _carrying_on(self, leg: Movement) -> tuple[int, ...]:
        if leg.role != "transfer_out":
            return ()
        return tuple(
            index
            for index, later in enumerate(self.movements)
            if later.role in _CARRYING_ON
        )

    @property
    def occurred_on(self) -> date:
        """The operation's place in history: the date of its earliest leg."""
        return min(movement.effective_on for movement in self.movements)

    @property
    def accounts(self) -> frozenset[UUID]:
        """The accounts its legs are at. A transit holder is none of them."""
        return frozenset(
            movement.holder
            for movement in self.movements
            if movement.holder != "transit"
        )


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
                dated_by="booked_on",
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
                dated_by="booked_on",
            ),
        )
    )


def plan_transfer(command: Transfer) -> PostingPlan:
    """Refused to its own account: its receipt would cover its own draw there."""
    _refuse(
        _not_positive(("quantity", command.quantity)),
        _same_account(command),
        _fee_refusals(command.fees),
        _out_of_order(
            "received_on", command.sent_on, command.received_on, RECEIVED_BEFORE_SENT
        ),
        _lot_refusals(command.lots, command.quantity),
    )
    return PostingPlan(
        (
            *_transfer_legs(command),
            *_fee_legs(command.fees, command.sent_on, "sent_on"),
        )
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
                dated_by="debit.booked_on",
            ),
            Movement(
                credit.account_id,
                credit.asset_id,
                credit.amount,
                credit.booked_on,
                "fx_credit",
                dated_by="credit.booked_on",
            ),
            *_fee_legs(command.fees, debit.booked_on, "debit.booked_on"),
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
    settled_on, settled_by = _settlement(command)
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
                dated_by="trade_on",
            ),
            Movement(
                command.cash_account_id,
                command.trade_currency.asset_id,
                command.trade_amount.copy_negate(),
                settled_on,
                "payment",
                dated_by=settled_by,
            ),
            *_fee_legs(command.fees, settled_on, settled_by),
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
    settled_on, settled_by = _settlement(command)
    return PostingPlan(
        (
            Movement(
                command.custody_account_id,
                command.asset_id,
                command.units.copy_negate(),
                command.trade_on,
                "sale",
                lots=_lots_out(command.lots),
                dated_by="trade_on",
            ),
            Movement(
                command.cash_account_id,
                command.cash_asset_id,
                command.proceeds,
                settled_on,
                "proceeds",
                dated_by=settled_by,
            ),
            *_fee_legs(command.fees, settled_on, settled_by),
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


def name_new_lots(
    plan: PostingPlan, lot_ids: Iterator[UUID]
) -> tuple[PostingPlan, tuple[OpenedLot, ...]]:
    """The plan with each lot it opens named from ``lot_ids``, and those lots.

    Named before its draws are attributed, so a draw can take units of a lot the
    plan itself opens, such as a buy's fee paid in the units bought.
    """
    opened: dict[NewLot, OpenedLot] = {}
    legs: list[Movement] = []
    for leg in plan.movements:
        lots: list[LotAllocation] = []
        for allocation in leg.lots:
            if isinstance(allocation.lot, NewLot):
                if allocation.lot not in opened:
                    opened[allocation.lot] = OpenedLot(
                        next(lot_ids), leg.asset_id, allocation.lot
                    )
                lots.append(replace(allocation, lot=opened[allocation.lot].id))
            else:
                lots.append(allocation)
        legs.append(replace(leg, lots=tuple(lots)))
    return replace(plan, movements=tuple(legs)), tuple(opened.values())


def named_lot(lot: UUID | NewLot) -> UUID:
    """The ID of a lot a leg carries, which ``name_new_lots`` gives a new one."""
    if isinstance(lot, NewLot):
        raise TypeError(
            "A lot a plan opens is named (name_new_lots) before its legs are"
            " attributed or written."
        )
    return lot


def attribute_draws[H: Hashable](
    plan: PostingPlan,
    held: Mapping[LotDraw, Sequence[HeldLeg[H]]],
    unmeasured: Collection[UUID] = (),
    uncertain: Collection[LotDraw] = (),
) -> PostingPlan:
    """The plan with the lots each draw in ``held`` comes from, on its legs.

    ``held`` maps a draw to its source's legs up to the end of its day, before the
    plan. The draws are attributed by day, then in leg order. The plan's own legs
    there up to a draw's day count too: what its earlier draws took, and what it
    brings in, such as a buy's new lot. The lots named
    come first, then the single candidate. Units no lot accounts for leave the
    draw's legs ``unresolved``. A draw from an ``unmeasured`` account, whose legs
    never say what it holds, takes only the lots named, as does one in
    ``uncertain``, dated where its source's history is incomplete. A draw left out
    of ``held``, such as one of cash, keeps its legs as they are.
    """
    legs = list(plan.movements)
    # By day, so a fee booked before its transfer draws first; then in leg order.
    draws = sorted(
        (draw for draw in plan.draws if draw in held),
        key=lambda draw: (draw.on, draw.legs[0]),
    )
    pending = {index for draw in draws for index in draw.legs}
    for draw in draws:
        pending.difference_update(draw.legs)
        source: list[HeldLeg[UUID]] = []
        if draw.account_id not in unmeasured and draw not in uncertain:
            before = [
                HeldLeg(
                    draw.account_id,
                    leg.quantity,
                    leg.effective_on,
                    leg.lots,
                    leg.lot_status,
                    leg.measured,
                )
                for leg in held[draw]
            ]
            source = [*before, *_own_legs(legs, draw, pending)]
        attribution = attribute_lots(draw.quantity, draw.lots, source, on=draw.on)
        for index in draw.legs:
            legs[index] = _attributed(legs[index], attribution)
    return replace(plan, movements=tuple(legs))


def refuse_fiat_trade(plan: PostingPlan, fiat: Collection[UUID]) -> None:
    """Refuse a buy or sell of cash: cash is in no lot.

    ``fiat`` holds the plan's assets that are fiat. An exchange of currencies is
    an ``fx``.
    """
    if any(leg.role in _TRADED and leg.asset_id in fiat for leg in plan.movements):
        raise InvalidField("asset_id", FIAT_ASSET)


def refuse_outside_open_days(
    plan: PostingPlan,
    opened_on: Mapping[UUID, date],
    closed_on: Mapping[UUID, date],
) -> None:
    """Refuse a leg dated before its account opened, or after it closed, at the
    field that dates it.

    The account held nothing the day before it opened, and a balance counts only
    the legs after that implicit anchor (docs/accounting.md#ledger-mode), so no
    balance would ever count an earlier leg. A closed account takes history up to
    and including its closing day, and nothing later
    (docs/accounting.md#closing-day). ``opened_on`` and ``closed_on`` hold the
    accounts whose day is known.
    """
    # A dict, so a field that dates several legs, as sent_on does a transfer's
    # sending leg and its fees, is named once.
    refused: dict[Refusal, None] = {}
    for leg in plan.movements:
        if leg.holder == "transit":
            continue
        opened, closed = opened_on.get(leg.holder), closed_on.get(leg.holder)
        if opened is not None and leg.effective_on < opened:
            refused[leg.dated_by, ACCOUNT_NOT_OPENED] = None
        elif closed is not None and leg.effective_on > closed:
            refused[leg.dated_by, ACCOUNT_CLOSED] = None
    _refuse(refused)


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
        dated_by="sent_on",
    )
    if command.received_on == command.sent_on:
        received = Movement(
            command.to_account_id,
            asset_id,
            quantity,
            command.sent_on,
            "transfer_in",
            lots=lots_in,
            dated_by="received_on",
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
        dated_by="sent_on",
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
            dated_by="received_on",
        ),
        Movement(
            command.to_account_id,
            asset_id,
            quantity,
            command.received_on,
            "transfer_in",
            lots=lots_in,
            dated_by="received_on",
        ),
    )


def _own_legs(
    legs: Sequence[Movement], draw: LotDraw, pending: Collection[int]
) -> list[HeldLeg[UUID]]:
    """The plan's legs at the draw's source, but its own and those still to draw."""
    return [
        HeldLeg(
            draw.account_id,
            leg.quantity,
            leg.effective_on,
            tuple(
                LotPortion(named_lot(allocation.lot), allocation.quantity)
                for allocation in leg.lots
            ),
            leg.lot_status,
        )
        for index, leg in enumerate(legs)
        if index not in pending
        and index not in draw.legs
        and leg.holder == draw.account_id
        and leg.asset_id == draw.asset_id
        and leg.role not in BETWEEN_BUCKETS
    ]


def _attributed(leg: Movement, attribution: Attribution) -> Movement:
    """``leg`` carrying the attributed lots, signed like it."""
    return replace(
        leg,
        lots=tuple(
            replace(lot, quantity=lot.quantity.copy_sign(leg.quantity))
            for lot in attribution.lots
        ),
        lot_status="unresolved" if attribution.unattributed else None,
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
                dated_by="booked_on",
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
                dated_by="booked_on",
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
                account_id,
                asset_id,
                quantity.copy_negate(),
                on,
                role,
                bucket=source,
                dated_by="on",
            ),
            Movement(
                account_id, asset_id, quantity, on, role, bucket=target, dated_by="on"
            ),
        )
    )


def _fee_legs(
    fees: tuple[ItemisedFee, ...], default_on: date, default_by: str
) -> tuple[Movement, ...]:
    """Each fee on its own ``booked_on``, or else on its operation's ``default_on``."""
    return tuple(
        Movement(
            fee.account_id,
            fee.asset_id,
            fee.quantity.copy_negate(),
            fee.booked_on or default_on,
            "fee",
            lots=_lots_out(fee.lots),
            dated_by=default_by if fee.booked_on is None else f"fees.{index}.booked_on",
        )
        for index, fee in enumerate(fees)
    )


def _settlement(command: Buy | Sell) -> tuple[date, str]:
    """The cash moves on settlement, or on the trade date when there is none."""
    if command.settle_on is None:
        return command.trade_on, "trade_on"
    return command.settle_on, "settle_on"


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
    return [
        *_not_positive(
            *(
                (f"fees.{index}.quantity", fee.quantity)
                for index, fee in enumerate(fees)
            )
        ),
        *(
            refusal
            for index, fee in enumerate(fees)
            for refusal in _lot_refusals(fee.lots, fee.quantity, f"fees.{index}.lots")
        ),
    ]


def _unstorable(path: str, derived: Decimal | None) -> list[Refusal]:
    """A total the plan derives can need more digits than any input it adds up."""
    return [] if derived is None or is_storable(derived) else [(path, SCALE_EXCEEDED)]


def _same_account(command: Transfer) -> list[Refusal]:
    if command.from_account_id == command.to_account_id:
        return [("to_account_id", SAME_ACCOUNT)]
    return []


def _out_of_order(
    path: str, earlier: date, later: date | None, reason: str
) -> list[Refusal]:
    return [(path, reason)] if later is not None and later < earlier else []


def _lot_refusals(
    portions: tuple[LotPortion, ...], moved: Decimal, path: str = "lots"
) -> list[Refusal]:
    """``lots[]`` at ``path`` may leave units unattributed
    (docs/accounting.md#lots-and-cost-lineage).

    The total is compared only when every quantity is positive: a negative portion
    would let it fit, and a negative ``moved`` is refused at its own field.
    """
    nonpositive = _not_positive(
        *(
            (f"{path}.{index}.quantity", portion.quantity)
            for index, portion in enumerate(portions)
        )
    )
    refused = [*nonpositive, *_repeated_lots(portions, path)]
    if nonpositive or moved <= 0:
        return refused
    with localcontext(LEDGER_CONTEXT):
        named = sum((portion.quantity for portion in portions), Decimal(0))
    if named > moved:
        refused.append((path, LOTS_EXCEED_QUANTITY))
    return refused


def _repeated_lots(portions: tuple[LotPortion, ...], path: str) -> list[Refusal]:
    seen: set[UUID] = set()
    refused: list[Refusal] = []
    for index, portion in enumerate(portions):
        if portion.lot_id in seen:
            refused.append((f"{path}.{index}.lot_id", DUPLICATE_LOT))
        seen.add(portion.lot_id)
    return refused

"""The lots a plan's legs draw their units from (docs/accounting.md#lots-and-cost-lineage)."""

from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest

from src.common.ids import new_id
from src.ledger.core.commands import (
    Buy,
    CashIn,
    CashOut,
    Command,
    Fee,
    FiatAsset,
    Fx,
    FxLeg,
    ItemisedFee,
    LotPortion,
    Restrict,
    Sell,
    TaxWithheld,
    Transfer,
)
from src.ledger.core.lots import HeldLeg
from src.ledger.core.movements import (
    LotAllocation,
    LotBasis,
    LotStatus,
    NewLot,
    Role,
)
from src.ledger.core.posting import (
    LotDraw,
    OpenedLot,
    PostingPlan,
    attribute_draws,
    name_new_lots,
    plan_operation,
)

BROKER_B = new_id()
BROKER_C = new_id()
SHARE = new_id()
RUB = new_id()
L1 = new_id()
L2 = new_id()
JUNE_3 = date(2024, 6, 3)
JUNE_5 = date(2024, 6, 5)
JUNE_10 = date(2024, 6, 10)

type LegLots = tuple[Role, tuple[LotAllocation, ...], LotStatus | None]


def transfer(*lots: LotPortion, fee: ItemisedFee | None = None) -> Transfer:
    """A02's transfer of 10 shares from Broker B to Broker C, with a fee in roubles."""
    return Transfer(
        from_account_id=BROKER_B,
        to_account_id=BROKER_C,
        asset_id=SHARE,
        quantity=Decimal(10),
        sent_on=JUNE_5,
        received_on=JUNE_10,
        lots=lots,
        fees=(fee or ItemisedFee(BROKER_B, RUB, Decimal(5)),),
    )


def in_lot(lot_id: UUID, quantity: int, at: UUID = BROKER_B) -> HeldLeg[UUID]:
    """A leg at ``at`` carrying ``quantity`` of the lot, before the plan."""
    return HeldLeg(
        at, Decimal(quantity), JUNE_3, (LotPortion(lot_id, Decimal(quantity)),)
    )


def legs(plan: PostingPlan) -> list[LegLots]:
    return [(leg.role, leg.lots, leg.lot_status) for leg in plan.movements]


def moved(
    lot_id: UUID, quantity: int, basis: LotBasis, status: LotStatus | None = None
) -> list[LegLots]:
    """The transfer's four legs of units, each carrying ``quantity`` of the lot."""

    def lot(sign: int) -> tuple[LotAllocation, ...]:
        return (LotAllocation(lot_id, Decimal(sign * quantity), basis),)

    return [
        ("transfer_out", lot(-1), status),
        ("transit_in", lot(1), status),
        ("transit_out", lot(-1), status),
        ("transfer_in", lot(1), status),
    ]


def attributed_from(plan: PostingPlan, *held: HeldLeg[UUID]) -> PostingPlan:
    """Attributes the plan's first draw, the units, from ``held``."""
    return attribute_draws(plan, {plan.draws[0]: list(held)})


FEE: LegLots = ("fee", (), None)


def test_a_transfer_draws_its_units_for_every_leg_and_its_fee_apart() -> None:
    named = LotPortion(L1, Decimal(4))

    assert plan_operation(transfer(named)).draws == (
        LotDraw(BROKER_B, SHARE, Decimal(10), JUNE_5, (named,), legs=(0, 1, 2, 3)),
        LotDraw(BROKER_B, RUB, Decimal(5), JUNE_5, (), legs=(4,)),
    )


def test_a_sale_draws_its_units_on_the_trade_date() -> None:
    sell = Sell(
        custody_account_id=BROKER_C,
        asset_id=SHARE,
        units=Decimal(4),
        cash_account_id=BROKER_C,
        cash_asset_id=RUB,
        proceeds=Decimal(520),
        trade_on=JUNE_10,
        settle_on=date(2024, 6, 12),
    )

    assert plan_operation(sell).draws == (
        LotDraw(BROKER_C, SHARE, Decimal(4), JUNE_10, (), legs=(0,)),
    )


def test_a_buy_draws_its_payment_and_not_the_units_it_opens_a_lot_for() -> None:
    buy = Buy(
        custody_account_id=BROKER_B,
        asset_id=SHARE,
        units=Decimal(10),
        cash_account_id=BROKER_B,
        trade_currency=FiatAsset(RUB, "RUB"),
        trade_amount=Decimal(1000),
        trade_on=JUNE_3,
    )

    assert plan_operation(buy).draws == (
        LotDraw(BROKER_B, RUB, Decimal(1000), JUNE_3, (), legs=(1,)),
    )


@pytest.mark.parametrize(
    "command",
    [
        CashOut(BROKER_B, SHARE, Decimal(3), JUNE_5),
        Fee(BROKER_B, SHARE, Decimal(3), JUNE_5),
        TaxWithheld(BROKER_B, SHARE, Decimal(3), JUNE_5),
        Fx(
            FxLeg(BROKER_B, SHARE, Decimal(3), JUNE_5),
            FxLeg(BROKER_B, RUB, Decimal(300), JUNE_5),
        ),
    ],
    ids=["cash_out", "fee", "tax_withheld", "fx"],
)
def test_a_leg_taking_units_out_of_an_account_draws_them(command: Command) -> None:
    assert plan_operation(command).draws == (
        LotDraw(BROKER_B, SHARE, Decimal(3), JUNE_5, (), legs=(0,)),
    )


@pytest.mark.parametrize(
    "command",
    [
        CashIn(BROKER_B, SHARE, Decimal(3), JUNE_5),
        Restrict(BROKER_B, SHARE, Decimal(3), JUNE_5, "Pledged"),
    ],
    ids=["cash_in", "restrict"],
)
def test_a_leg_leaving_its_units_in_the_account_draws_nothing(
    command: Command,
) -> None:
    assert plan_operation(command).draws == ()


def test_a02_the_single_candidate_moves_with_every_leg_of_the_units() -> None:
    plan = attributed_from(plan_operation(transfer()), in_lot(L1, 10))

    assert legs(plan) == [*moved(L1, 10, "single_candidate"), FEE]


def test_a_fee_in_the_units_draws_on_what_the_transfer_left_of_their_lot() -> None:
    """Without it, the lot would keep the unit the fee took at the sender."""
    plan = plan_operation(transfer(fee=ItemisedFee(BROKER_B, SHARE, Decimal(1))))
    units, fee = plan.draws

    attributed = attribute_draws(plan, {units: [in_lot(L1, 11)], fee: [in_lot(L1, 11)]})

    assert legs(attributed) == [
        *moved(L1, 10, "single_candidate"),
        ("fee", (LotAllocation(L1, Decimal(-1), "single_candidate"),), None),
    ]


def test_with_two_candidates_the_units_move_unresolved() -> None:
    plan = attributed_from(plan_operation(transfer()), in_lot(L1, 10), in_lot(L2, 10))

    assert legs(plan) == [
        ("transfer_out", (), "unresolved"),
        ("transit_in", (), "unresolved"),
        ("transit_out", (), "unresolved"),
        ("transfer_in", (), "unresolved"),
        FEE,
    ]


def test_units_owed_after_an_unresolved_draw_leave_the_next_unresolved() -> None:
    held = [
        in_lot(L1, 15),
        HeldLeg(BROKER_B, Decimal(5), JUNE_3),
        HeldLeg(BROKER_B, Decimal(-5), JUNE_3, lot_status="unresolved"),
    ]

    plan = attributed_from(plan_operation(transfer()), *held)

    assert {status for _, _, status in legs(plan)[:4]} == {"unresolved"}


def test_lots_naming_fewer_units_than_move_leave_the_rest_unresolved() -> None:
    plan = attributed_from(
        plan_operation(transfer(LotPortion(L1, Decimal(6)))), in_lot(L1, 10)
    )

    assert legs(plan) == [*moved(L1, 6, "explicit", "unresolved"), FEE]


def test_lots_naming_every_unit_resolve_the_units() -> None:
    plan = attributed_from(
        plan_operation(transfer(LotPortion(L1, Decimal(10)))), in_lot(L2, 10)
    )

    assert legs(plan) == [*moved(L1, 10, "explicit"), FEE]


NEW_LOT = new_id()


def bought_with_a_fee_in_the_units() -> PostingPlan:
    """A buy of 10 shares into Broker B, which pays 1 share as its fee there,
    with the lot it opens named NEW_LOT."""
    buy = Buy(
        custody_account_id=BROKER_B,
        asset_id=SHARE,
        units=Decimal(10),
        cash_account_id=BROKER_B,
        trade_currency=FiatAsset(RUB, "RUB"),
        trade_amount=Decimal(1000),
        trade_on=JUNE_3,
        fees=(ItemisedFee(BROKER_B, SHARE, Decimal(1)),),
    )
    plan, _ = name_new_lots(plan_operation(buy), iter([NEW_LOT]))
    return plan


def test_a_buys_new_lot_is_named_before_its_legs_draw_on_it() -> None:
    plan = plan_operation(
        Buy(
            custody_account_id=BROKER_B,
            asset_id=SHARE,
            units=Decimal(10),
            cash_account_id=BROKER_B,
            trade_currency=FiatAsset(RUB, "RUB"),
            trade_amount=Decimal(1000),
            trade_on=JUNE_3,
        )
    )
    [new_lot] = plan.movements[0].lots
    assert isinstance(new_lot.lot, NewLot)

    named, opened = name_new_lots(plan, iter([NEW_LOT]))

    assert named.movements[0].lots == (LotAllocation(NEW_LOT, Decimal(10), "explicit"),)
    assert opened == (OpenedLot(NEW_LOT, SHARE, new_lot.lot),)


def test_a_fee_in_the_units_bought_draws_on_the_lot_the_buy_opens() -> None:
    plan = bought_with_a_fee_in_the_units()
    fee = plan.draws[-1]

    attributed = attribute_draws(plan, {fee: []})

    assert legs(attributed)[-1] == (
        "fee",
        (LotAllocation(NEW_LOT, Decimal(-1), "single_candidate"),),
        None,
    )


def test_a_fee_in_the_units_bought_beside_an_older_lot_is_unresolved() -> None:
    """Either lot could have paid it, so neither is guessed."""
    plan = bought_with_a_fee_in_the_units()
    fee = plan.draws[-1]

    attributed = attribute_draws(plan, {fee: [in_lot(L1, 5)]})

    assert legs(attributed)[-1] == ("fee", (), "unresolved")


def test_a_fee_at_the_receiver_counts_the_units_the_transfer_brings() -> None:
    same_day = Transfer(
        from_account_id=BROKER_B,
        to_account_id=BROKER_C,
        asset_id=SHARE,
        quantity=Decimal(4),
        sent_on=JUNE_5,
        received_on=JUNE_5,
        lots=(LotPortion(L1, Decimal(4)),),
        fees=(ItemisedFee(BROKER_C, SHARE, Decimal(1)),),
    )
    plan = plan_operation(same_day)
    units, fee = plan.draws
    at_broker_c = in_lot(L2, 10, at=BROKER_C)

    attributed = attribute_draws(plan, {units: [in_lot(L1, 4)], fee: [at_broker_c]})

    assert legs(attributed)[-1] == ("fee", (), "unresolved")


def test_a_plans_own_lot_is_named_before_its_draws_are_attributed() -> None:
    """Unnamed, the lot the buy opens would look like units of no lot."""
    buy = Buy(
        custody_account_id=BROKER_B,
        asset_id=SHARE,
        units=Decimal(10),
        cash_account_id=BROKER_B,
        trade_currency=FiatAsset(RUB, "RUB"),
        trade_amount=Decimal(1000),
        trade_on=JUNE_3,
        fees=(ItemisedFee(BROKER_B, SHARE, Decimal(1)),),
    )
    plan = plan_operation(buy)

    with pytest.raises(TypeError, match="named"):
        attribute_draws(plan, {plan.draws[-1]: []})


def test_draws_are_attributed_in_date_order() -> None:
    """The fee booked on Monday empties L1, so only L2 can supply Wednesday's units."""
    monday, tuesday = date(2024, 6, 3), date(2024, 6, 4)
    plan = plan_operation(
        transfer(fee=ItemisedFee(BROKER_B, SHARE, Decimal(5), booked_on=monday))
    )
    history = [
        HeldLeg(BROKER_B, Decimal(5), monday, (LotPortion(L1, Decimal(5)),)),
        HeldLeg(BROKER_B, Decimal(10), tuesday, (LotPortion(L2, Decimal(10)),)),
    ]

    attributed = attribute_draws(plan, dict.fromkeys(plan.draws, history))

    assert legs(attributed) == [
        *moved(L2, 10, "single_candidate"),
        ("fee", (LotAllocation(L1, Decimal(-5), "single_candidate"),), None),
    ]

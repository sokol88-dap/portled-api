"""The legs each operation type posts (docs/accounting.md#operation-variants)."""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from inspect import signature
from typing import get_args

import pytest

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
    InvalidFields,
)
from src.common.ids import new_id
from src.ledger.core.commands import (
    Buy,
    CashIn,
    CashOut,
    Command,
    DisclosedAmount,
    Dividend,
    Fee,
    FiatAsset,
    Fx,
    FxLeg,
    IncomeComponents,
    Interest,
    ItemisedFee,
    LotPortion,
    OperationType,
    Release,
    Restrict,
    Sell,
    TaxWithheld,
    Transfer,
)
from src.ledger.core.movements import Component, LotAllocation, Movement, NewLot, Role
from src.ledger.core.posting import (
    PLANS,
    PostingPlan,
    plan_operation,
    refuse_fiat_trade,
    refuse_outside_open_days,
)

BROKER_C = new_id()
BROKER_D = new_id()
DEPOSIT = new_id()
SHARE = new_id()
RUB = new_id()
GEL = new_id()
USD = new_id()
LOT = new_id()
JUNE_3 = date(2024, 6, 3)
JUNE_5 = date(2024, 6, 5)
JUNE_11 = date(2024, 6, 11)
JUNE_13 = date(2024, 6, 13)
LOT_IN = (LotAllocation(LOT, Decimal(4), basis="explicit"),)
LOT_OUT = (LotAllocation(LOT, Decimal(-4), basis="explicit"),)


@pytest.mark.parametrize(
    ("kind", "quantity", "role"),
    [(CashIn, Decimal(50), "cash_in"), (CashOut, Decimal(-50), "cash_out")],
    ids=["cash_in", "cash_out"],
)
def test_cash_changes_one_account(
    kind: type[CashIn | CashOut], quantity: Decimal, role: Role
) -> None:
    plan = plan_operation(kind(DEPOSIT, GEL, Decimal(50), JUNE_3))

    assert plan == PostingPlan((Movement(DEPOSIT, GEL, quantity, JUNE_3, role),))


def test_a_transfer_received_later_passes_through_its_transit_holder() -> None:
    transfer = Transfer(
        from_account_id=BROKER_C,
        to_account_id=BROKER_D,
        asset_id=SHARE,
        quantity=Decimal(4),
        sent_on=JUNE_11,
        received_on=JUNE_13,
        lots=(LotPortion(LOT, Decimal(4)),),
    )

    assert plan_operation(transfer).movements == (
        Movement(BROKER_C, SHARE, Decimal(-4), JUNE_11, "transfer_out", lots=LOT_OUT),
        Movement(
            "transit",
            SHARE,
            Decimal(4),
            JUNE_11,
            "transit_in",
            bucket="in_transit",
            lots=LOT_IN,
        ),
        Movement(
            "transit",
            SHARE,
            Decimal(-4),
            JUNE_13,
            "transit_out",
            bucket="in_transit",
            lots=LOT_OUT,
        ),
        Movement(BROKER_D, SHARE, Decimal(4), JUNE_13, "transfer_in", lots=LOT_IN),
    )


def test_a_transfer_with_no_receipt_stays_in_transit() -> None:
    transfer = Transfer(
        from_account_id=BROKER_C,
        to_account_id=BROKER_D,
        asset_id=SHARE,
        quantity=Decimal(4),
        sent_on=JUNE_11,
    )

    assert plan_operation(transfer).movements == (
        Movement(BROKER_C, SHARE, Decimal(-4), JUNE_11, "transfer_out"),
        Movement(
            "transit", SHARE, Decimal(4), JUNE_11, "transit_in", bucket="in_transit"
        ),
    )


def test_a_transfer_received_before_it_was_sent_is_refused() -> None:
    transfer = Transfer(
        from_account_id=BROKER_C,
        to_account_id=BROKER_D,
        asset_id=SHARE,
        quantity=Decimal(4),
        sent_on=JUNE_13,
        received_on=JUNE_11,
    )

    with pytest.raises(InvalidFields) as refusal:
        plan_operation(transfer)

    assert refusal.value.fields == (("received_on", RECEIVED_BEFORE_SENT),)


def test_a_transfer_to_its_own_account_is_refused() -> None:
    """Its receipt would cover its own draw, even of a lot the account never held."""
    transfer = Transfer(
        from_account_id=BROKER_C,
        to_account_id=BROKER_C,
        asset_id=SHARE,
        quantity=Decimal(4),
        sent_on=JUNE_11,
        received_on=JUNE_11,
        lots=(LotPortion(LOT, Decimal(4)),),
    )

    with pytest.raises(InvalidFields) as refusal:
        plan_operation(transfer)

    assert refusal.value.fields == (("to_account_id", SAME_ACCOUNT),)


@pytest.mark.parametrize(
    "command",
    [
        Transfer(
            from_account_id=BROKER_C,
            to_account_id=BROKER_D,
            asset_id=SHARE,
            quantity=Decimal(4),
            sent_on=JUNE_11,
            lots=(LotPortion(LOT, Decimal(3)), LotPortion(new_id(), Decimal("1.5"))),
        ),
        Sell(
            custody_account_id=BROKER_C,
            asset_id=SHARE,
            units=Decimal(4),
            cash_account_id=DEPOSIT,
            cash_asset_id=RUB,
            proceeds=Decimal(520),
            trade_on=JUNE_11,
            lots=(LotPortion(LOT, Decimal("4.000000000000000001")),),
        ),
    ],
    ids=["transfer", "sell"],
)
def test_lots_naming_more_units_than_move_are_refused(command: Transfer | Sell) -> None:
    with pytest.raises(InvalidFields) as refusal:
        plan_operation(command)

    assert refusal.value.fields == (("lots", LOTS_EXCEED_QUANTITY),)


def test_lot_portions_that_are_not_positive_are_each_refused() -> None:
    transfer = Transfer(
        from_account_id=BROKER_C,
        to_account_id=BROKER_D,
        asset_id=SHARE,
        quantity=Decimal(4),
        sent_on=JUNE_11,
        lots=(
            LotPortion(LOT, Decimal(10)),
            LotPortion(new_id(), Decimal(-6)),
            LotPortion(new_id(), Decimal(0)),
        ),
    )

    with pytest.raises(InvalidFields) as refusal:
        plan_operation(transfer)

    assert refusal.value.fields == (
        ("lots.1.quantity", NOT_POSITIVE),
        ("lots.2.quantity", NOT_POSITIVE),
    )


def test_fx_keeps_each_legs_own_account_amount_and_date() -> None:
    fx = Fx(
        debit=FxLeg(DEPOSIT, USD, Decimal("100.00"), JUNE_3),
        credit=FxLeg(BROKER_C, GEL, Decimal("271.35"), JUNE_5),
        fees=(ItemisedFee(DEPOSIT, USD, Decimal("0.50")),),
    )

    assert plan_operation(fx).movements == (
        Movement(DEPOSIT, USD, Decimal("-100.00"), JUNE_3, "fx_debit"),
        Movement(BROKER_C, GEL, Decimal("271.35"), JUNE_5, "fx_credit"),
        Movement(DEPOSIT, USD, Decimal("-0.50"), JUNE_3, "fee"),
    )


def test_an_operation_occurs_on_the_date_of_its_earliest_leg() -> None:
    fx = Fx(
        debit=FxLeg(DEPOSIT, USD, Decimal("100.00"), JUNE_5),
        credit=FxLeg(BROKER_C, GEL, Decimal("271.35"), JUNE_3),
        fees=(ItemisedFee(DEPOSIT, USD, Decimal("0.50"), booked_on=JUNE_11),),
    )

    assert plan_operation(fx).occurred_on == JUNE_3


def buy(fees: tuple[ItemisedFee, ...] = (), settle_on: date | None = None) -> Buy:
    return Buy(
        custody_account_id=BROKER_C,
        asset_id=SHARE,
        units=Decimal(10),
        cash_account_id=DEPOSIT,
        trade_currency=FiatAsset(RUB, "RUB"),
        trade_amount=Decimal(1000),
        trade_on=JUNE_3,
        settle_on=settle_on,
        fees=fees,
    )


def test_a_buy_opens_a_lot_and_pays_on_settlement() -> None:
    fees = (ItemisedFee(DEPOSIT, RUB, Decimal("1.5")),)
    lot = NewLot(JUNE_3, Decimal(10), Decimal(1000), "RUB", Decimal("1.5"))

    assert plan_operation(buy(fees, settle_on=JUNE_5)).movements == (
        Movement(
            BROKER_C,
            SHARE,
            Decimal(10),
            JUNE_3,
            "purchase",
            lots=(LotAllocation(lot, Decimal(10), basis="explicit"),),
        ),
        Movement(DEPOSIT, RUB, Decimal(-1000), JUNE_5, "payment"),
        Movement(DEPOSIT, RUB, Decimal("-1.5"), JUNE_5, "fee"),
    )


@pytest.mark.parametrize(
    "command",
    [
        buy(),
        Sell(
            custody_account_id=BROKER_C,
            asset_id=SHARE,
            units=Decimal(4),
            cash_account_id=DEPOSIT,
            cash_asset_id=RUB,
            proceeds=Decimal(520),
            trade_on=JUNE_11,
        ),
    ],
    ids=["buy", "sell"],
)
def test_a_trade_of_cash_is_refused(command: Buy | Sell) -> None:
    """Cash is in no lot: an exchange of currencies is an ``fx``."""
    plan = plan_operation(command)

    with pytest.raises(InvalidFields) as refusal:
        refuse_fiat_trade(plan, fiat={SHARE})

    assert refusal.value.fields == (("asset_id", FIAT_ASSET),)
    refuse_fiat_trade(plan, fiat={RUB})


def test_a_buy_settled_before_its_trade_date_is_refused() -> None:
    settled_early = replace(buy(), trade_on=JUNE_5, settle_on=JUNE_3)

    with pytest.raises(InvalidFields) as refusal:
        plan_operation(settled_early)

    assert refusal.value.fields == (("settle_on", SETTLED_BEFORE_TRADED),)


def test_a_buy_with_no_settlement_date_pays_on_the_trade_date() -> None:
    payment = plan_operation(buy()).movements[1]

    assert payment == Movement(DEPOSIT, RUB, Decimal(-1000), JUNE_3, "payment")


@pytest.mark.parametrize(
    ("fees", "fee_amount"),
    [
        ((), Decimal(0)),
        (
            (
                ItemisedFee(DEPOSIT, RUB, Decimal("1.5")),
                ItemisedFee(BROKER_C, RUB, Decimal("0.25")),
            ),
            Decimal("1.75"),
        ),
        (
            (
                ItemisedFee(DEPOSIT, RUB, Decimal("1.5")),
                ItemisedFee(DEPOSIT, USD, Decimal("0.02")),
            ),
            None,
        ),
    ],
    ids=["no_fees", "fees_in_the_trade_currency", "a_fee_in_another_asset"],
)
def test_a_lots_fee_amount_sums_fees_in_the_trade_currency(
    fees: tuple[ItemisedFee, ...], fee_amount: Decimal | None
) -> None:
    lot = plan_operation(buy(fees)).movements[0].lots[0].lot

    assert isinstance(lot, NewLot)
    assert lot.fee_amount == fee_amount


def test_a_sell_reduces_the_named_lot_and_credits_the_proceeds() -> None:
    sell = Sell(
        custody_account_id=BROKER_C,
        asset_id=SHARE,
        units=Decimal(4),
        cash_account_id=DEPOSIT,
        cash_asset_id=RUB,
        proceeds=Decimal(520),
        trade_on=JUNE_11,
        lots=(LotPortion(LOT, Decimal(4)),),
        fees=(ItemisedFee(DEPOSIT, RUB, Decimal(2)),),
    )

    assert plan_operation(sell).movements == (
        Movement(BROKER_C, SHARE, Decimal(-4), JUNE_11, "sale", lots=LOT_OUT),
        Movement(DEPOSIT, RUB, Decimal(520), JUNE_11, "proceeds"),
        Movement(DEPOSIT, RUB, Decimal(-2), JUNE_11, "fee"),
    )


def test_interest_posts_the_net_once_and_keeps_its_components() -> None:
    interest = Interest(
        account_id=DEPOSIT,
        asset_id=GEL,
        net_amount=Decimal(17),
        booked_on=JUNE_3,
        components=IncomeComponents(
            gross=DisclosedAmount(GEL, Decimal(20)),
            withholding=(DisclosedAmount(GEL, Decimal("2.6"), account_id=DEPOSIT),),
            fees=(DisclosedAmount(USD, Decimal("0.15")),),
        ),
    )

    assert plan_operation(interest).movements == (
        Movement(
            DEPOSIT,
            GEL,
            Decimal(17),
            JUNE_3,
            "interest",
            components=(
                Component(kind="gross", asset_id=GEL, amount=Decimal(20)),
                Component(
                    kind="withholding",
                    asset_id=GEL,
                    amount=Decimal("2.6"),
                    account_id=DEPOSIT,
                ),
                Component(kind="fee", asset_id=USD, amount=Decimal("0.15")),
            ),
        ),
    )


def test_a_dividend_with_nothing_disclosed_posts_only_the_net() -> None:
    dividend = Dividend(
        account_id=BROKER_C, asset_id=USD, net_amount=Decimal("8.40"), booked_on=JUNE_5
    )

    assert plan_operation(dividend) == PostingPlan(
        (Movement(BROKER_C, USD, Decimal("8.40"), JUNE_5, "dividend"),)
    )


@pytest.mark.parametrize(
    ("kind", "role"),
    [(Fee, "fee"), (TaxWithheld, "tax_withheld")],
    ids=["fee", "tax_withheld"],
)
def test_a_separately_booked_charge_debits_one_account(
    kind: type[Fee | TaxWithheld], role: Role
) -> None:
    plan = plan_operation(kind(BROKER_C, USD, Decimal(3), JUNE_5))

    assert plan == PostingPlan((Movement(BROKER_C, USD, Decimal(-3), JUNE_5, role),))


def test_restrict_moves_units_from_available_to_blocked() -> None:
    plan = plan_operation(Restrict(BROKER_C, SHARE, Decimal(2), JUNE_5, "Pledged"))

    assert plan.movements == (
        Movement(BROKER_C, SHARE, Decimal(-2), JUNE_5, "restrict", bucket="available"),
        Movement(BROKER_C, SHARE, Decimal(2), JUNE_5, "restrict", bucket="blocked"),
    )


def test_release_moves_units_from_blocked_back_to_available() -> None:
    plan = plan_operation(Release(BROKER_C, SHARE, Decimal(2), JUNE_13, "Pledged"))

    assert plan.movements == (
        Movement(BROKER_C, SHARE, Decimal(-2), JUNE_13, "release", bucket="blocked"),
        Movement(BROKER_C, SHARE, Decimal(2), JUNE_13, "release", bucket="available"),
    )


SELL = Sell(
    custody_account_id=BROKER_C,
    asset_id=SHARE,
    units=Decimal(4),
    cash_account_id=DEPOSIT,
    cash_asset_id=RUB,
    proceeds=Decimal(520),
    trade_on=JUNE_11,
)
FX = Fx(
    debit=FxLeg(DEPOSIT, USD, Decimal(100), JUNE_3),
    credit=FxLeg(BROKER_C, GEL, Decimal(271), JUNE_3),
)
TRANSFER = Transfer(
    from_account_id=BROKER_C,
    to_account_id=BROKER_D,
    asset_id=SHARE,
    quantity=Decimal(4),
    sent_on=JUNE_11,
)
ZERO_FEE = (ItemisedFee(DEPOSIT, RUB, Decimal(0)),)


@pytest.mark.parametrize(
    ("command", "path"),
    [
        (CashIn(DEPOSIT, GEL, Decimal(0), JUNE_3), "quantity"),
        (CashOut(DEPOSIT, GEL, Decimal(-1), JUNE_3), "quantity"),
        (replace(TRANSFER, quantity=Decimal(0)), "quantity"),
        (replace(TRANSFER, fees=ZERO_FEE), "fees.0.quantity"),
        (replace(FX, debit=replace(FX.debit, amount=Decimal(0))), "debit.amount"),
        (replace(FX, credit=replace(FX.credit, amount=Decimal(-1))), "credit.amount"),
        (replace(FX, fees=ZERO_FEE), "fees.0.quantity"),
        (replace(buy(), units=Decimal(0)), "units"),
        (replace(buy(), trade_amount=Decimal(0)), "trade_amount"),
        (buy(fees=ZERO_FEE), "fees.0.quantity"),
        (replace(SELL, units=Decimal(0)), "units"),
        (replace(SELL, proceeds=Decimal(0)), "proceeds"),
        (replace(SELL, fees=ZERO_FEE), "fees.0.quantity"),
        (Interest(DEPOSIT, GEL, Decimal(0), JUNE_3), "net_amount"),
        (Dividend(BROKER_C, USD, Decimal(-1), JUNE_5), "net_amount"),
        (Fee(BROKER_C, USD, Decimal(0), JUNE_5), "amount"),
        (TaxWithheld(BROKER_C, USD, Decimal(0), JUNE_5), "amount"),
        (Restrict(BROKER_C, SHARE, Decimal(0), JUNE_5, "Pledged"), "quantity"),
        (Release(BROKER_C, SHARE, Decimal(-2), JUNE_5, "Pledged"), "quantity"),
    ],
    ids=[
        "cash_in",
        "cash_out",
        "transfer",
        "transfer_fee",
        "fx_debit",
        "fx_credit",
        "fx_fee",
        "buy_units",
        "buy_trade_amount",
        "buy_fee",
        "sell_units",
        "sell_proceeds",
        "sell_fee",
        "interest",
        "dividend",
        "fee",
        "tax_withheld",
        "restrict",
        "release",
    ],
)
def test_an_amount_that_is_not_positive_is_refused_at_its_field(
    command: Command, path: str
) -> None:
    with pytest.raises(InvalidFields) as refusal:
        plan_operation(command)

    assert refusal.value.fields == ((path, NOT_POSITIVE),)


def test_a_negative_quantity_is_not_blamed_on_the_lots() -> None:
    with pytest.raises(InvalidFields) as refusal:
        plan_operation(replace(SELL, units=Decimal(-4)))

    assert refusal.value.fields == (("units", NOT_POSITIVE),)


def test_a_lot_named_twice_is_refused() -> None:
    twice = (LotPortion(LOT, Decimal(2)), LotPortion(LOT, Decimal(2)))

    with pytest.raises(InvalidFields) as refusal:
        plan_operation(replace(TRANSFER, lots=twice))

    assert refusal.value.fields == (("lots.1.lot_id", DUPLICATE_LOT),)


def test_every_refusal_is_named_at_once() -> None:
    transfer = replace(
        TRANSFER,
        quantity=Decimal(-4),
        sent_on=JUNE_13,
        received_on=JUNE_11,
        lots=(LotPortion(LOT, Decimal(2)),),
        fees=ZERO_FEE,
    )

    with pytest.raises(InvalidFields) as refusal:
        plan_operation(transfer)

    assert refusal.value.fields == (
        ("quantity", NOT_POSITIVE),
        ("fees.0.quantity", NOT_POSITIVE),
        ("received_on", RECEIVED_BEFORE_SENT),
    )


def test_every_command_type_has_a_plan_for_its_own_class() -> None:
    planned = {
        kind: signature(plan).parameters["command"].annotation
        for kind, plan in PLANS.items()
    }

    assert planned == {kind: kind for kind in get_args(Command.__value__)}


def test_each_command_names_its_own_operation_type() -> None:
    named = [kind.operation_type for kind in get_args(Command.__value__)]

    assert sorted(named) == sorted(get_args(OperationType.__value__))


def test_a_sell_credits_the_proceeds_and_its_fees_on_settlement() -> None:
    sell = replace(
        SELL, settle_on=JUNE_13, fees=(ItemisedFee(DEPOSIT, RUB, Decimal(2)),)
    )

    assert plan_operation(sell).movements == (
        Movement(BROKER_C, SHARE, Decimal(-4), JUNE_11, "sale"),
        Movement(DEPOSIT, RUB, Decimal(520), JUNE_13, "proceeds"),
        Movement(DEPOSIT, RUB, Decimal(-2), JUNE_13, "fee"),
    )


def test_a_sell_settled_before_its_trade_date_is_refused() -> None:
    with pytest.raises(InvalidFields) as refusal:
        plan_operation(replace(SELL, settle_on=JUNE_5))

    assert refusal.value.fields == (("settle_on", SETTLED_BEFORE_TRADED),)


def test_an_itemised_fee_keeps_its_own_booking_date() -> None:
    fx = replace(
        FX,
        credit=replace(FX.credit, booked_on=JUNE_5),
        fees=(ItemisedFee(BROKER_C, GEL, Decimal(1), booked_on=JUNE_5),),
    )

    assert plan_operation(fx).movements[2] == Movement(
        BROKER_C, GEL, Decimal(-1), JUNE_5, "fee"
    )


def test_fees_too_large_to_sum_into_the_lot_are_refused() -> None:
    fee = ItemisedFee(DEPOSIT, RUB, Decimal(50000000000000000000))

    with pytest.raises(InvalidFields) as refusal:
        plan_operation(buy(fees=(fee, fee)))

    assert refusal.value.fields == (("fees", SCALE_EXCEEDED),)


def test_a_repeated_lot_does_not_hide_an_excess() -> None:
    twice = (LotPortion(LOT, Decimal(3)), LotPortion(LOT, Decimal(3)))

    with pytest.raises(InvalidFields) as refusal:
        plan_operation(replace(TRANSFER, lots=twice))

    assert refusal.value.fields == (
        ("lots.1.lot_id", DUPLICATE_LOT),
        ("lots", LOTS_EXCEED_QUANTITY),
    )


JUNE_2 = date(2024, 6, 2)
JUNE_4 = date(2024, 6, 4)


@pytest.mark.parametrize(
    ("command", "dated_by"),
    [
        (CashIn(DEPOSIT, GEL, Decimal(1), JUNE_3), ["booked_on"]),
        (
            Transfer(
                BROKER_C,
                BROKER_D,
                SHARE,
                Decimal(4),
                JUNE_11,
                JUNE_13,
                fees=(
                    ItemisedFee(BROKER_C, RUB, Decimal(1)),
                    ItemisedFee(BROKER_C, RUB, Decimal(1), booked_on=JUNE_13),
                ),
            ),
            [
                "sent_on",
                "sent_on",
                "received_on",
                "received_on",
                "sent_on",
                "fees.1.booked_on",
            ],
        ),
        (
            Transfer(BROKER_C, BROKER_D, SHARE, Decimal(4), JUNE_11, JUNE_11),
            ["sent_on", "received_on"],
        ),
        (
            Fx(
                FxLeg(DEPOSIT, USD, Decimal(1), JUNE_3),
                FxLeg(DEPOSIT, GEL, Decimal(2), JUNE_5),
                fees=(ItemisedFee(DEPOSIT, USD, Decimal(1)),),
            ),
            ["debit.booked_on", "credit.booked_on", "debit.booked_on"],
        ),
        (
            buy((ItemisedFee(DEPOSIT, RUB, Decimal(1)),), settle_on=JUNE_5),
            ["trade_on", "settle_on", "settle_on"],
        ),
        (buy(), ["trade_on", "trade_on"]),
        (
            Sell(BROKER_C, SHARE, Decimal(4), DEPOSIT, RUB, Decimal(400), JUNE_11),
            ["trade_on", "trade_on"],
        ),
        (Interest(DEPOSIT, GEL, Decimal(20), JUNE_3), ["booked_on"]),
        (TaxWithheld(DEPOSIT, GEL, Decimal(2), JUNE_3), ["booked_on"]),
        (Restrict(BROKER_C, SHARE, Decimal(2), JUNE_13, "Pledged"), ["on", "on"]),
    ],
    ids=[
        "cash_in",
        "transfer",
        "same_day",
        "fx",
        "buy",
        "buy_unsettled",
        "sell",
        "interest",
        "charge",
        "restrict",
    ],
)
def test_each_leg_names_the_field_that_dates_it(
    command: Command, dated_by: list[str]
) -> None:
    assert [leg.dated_by for leg in plan_operation(command).movements] == dated_by


def test_legs_dated_before_their_account_opens_are_refused_at_their_fields() -> None:
    transfer = Transfer(
        BROKER_C,
        BROKER_D,
        SHARE,
        Decimal(4),
        JUNE_3,
        JUNE_5,
        fees=(ItemisedFee(BROKER_C, RUB, Decimal(1)),),
    )

    with pytest.raises(InvalidFields) as refusal:
        refuse_outside_open_days(
            plan_operation(transfer), {BROKER_C: JUNE_4, BROKER_D: JUNE_11}, {}
        )

    assert refusal.value.fields == (
        ("sent_on", ACCOUNT_NOT_OPENED),
        ("received_on", ACCOUNT_NOT_OPENED),
    )


def test_legs_from_the_opening_day_on_and_at_unknown_openings_pass() -> None:
    transfer = Transfer(BROKER_C, BROKER_D, SHARE, Decimal(4), JUNE_3, JUNE_5)

    refuse_outside_open_days(plan_operation(transfer), {BROKER_D: JUNE_5}, {})


def test_legs_dated_after_their_account_closes_are_refused_at_their_fields() -> None:
    """The fee is booked on sent_on too, so sent_on is named once."""
    transfer = Transfer(
        BROKER_C,
        BROKER_D,
        SHARE,
        Decimal(4),
        JUNE_3,
        JUNE_5,
        fees=(ItemisedFee(BROKER_C, RUB, Decimal(1)),),
    )

    with pytest.raises(InvalidFields) as refusal:
        refuse_outside_open_days(
            plan_operation(transfer), {}, {BROKER_C: JUNE_2, BROKER_D: JUNE_4}
        )

    assert refusal.value.fields == (
        ("sent_on", ACCOUNT_CLOSED),
        ("received_on", ACCOUNT_CLOSED),
    )


def test_legs_up_to_and_on_the_closing_day_and_at_open_accounts_pass() -> None:
    transfer = Transfer(BROKER_C, BROKER_D, SHARE, Decimal(4), JUNE_3, JUNE_5)

    refuse_outside_open_days(plan_operation(transfer), {}, {BROKER_D: JUNE_5})


def test_a_leg_before_opening_and_one_after_closing_are_refused_together() -> None:
    transfer = Transfer(BROKER_C, BROKER_D, SHARE, Decimal(4), JUNE_3, JUNE_5)

    with pytest.raises(InvalidFields) as refusal:
        refuse_outside_open_days(
            plan_operation(transfer), {BROKER_C: JUNE_4}, {BROKER_D: JUNE_4}
        )

    assert refusal.value.fields == (
        ("sent_on", ACCOUNT_NOT_OPENED),
        ("received_on", ACCOUNT_CLOSED),
    )


def test_a_plan_names_the_accounts_its_legs_are_at() -> None:
    transfer = Transfer(
        BROKER_C,
        BROKER_D,
        SHARE,
        Decimal(4),
        JUNE_3,
        fees=(ItemisedFee(DEPOSIT, RUB, Decimal(1)),),
    )

    assert plan_operation(transfer).accounts == {BROKER_C, DEPOSIT}


def fee_in_shares(*lots: LotPortion) -> Sell:
    """SELL, with a fee of 2 shares at custody naming ``lots``."""
    return replace(SELL, fees=(ItemisedFee(BROKER_C, SHARE, Decimal(2), lots=lots),))


def test_a_fee_carries_the_lots_its_command_names() -> None:
    fee_leg = plan_operation(fee_in_shares(LotPortion(LOT, Decimal(2)))).movements[-1]

    assert fee_leg.lots == (LotAllocation(LOT, Decimal(-2), basis="explicit"),)


@pytest.mark.parametrize(
    ("lots", "refused"),
    [
        ((LotPortion(LOT, Decimal(3)),), ("fees.0.lots", LOTS_EXCEED_QUANTITY)),
        ((LotPortion(LOT, Decimal(0)),), ("fees.0.lots.0.quantity", NOT_POSITIVE)),
        (
            (LotPortion(LOT, Decimal(1)), LotPortion(LOT, Decimal(1))),
            ("fees.0.lots.1.lot_id", DUPLICATE_LOT),
        ),
    ],
    ids=["more-than-the-fee", "not-positive", "named-twice"],
)
def test_a_fees_lots_are_refused_at_its_own_fields(
    lots: tuple[LotPortion, ...], refused: tuple[str, str]
) -> None:
    with pytest.raises(InvalidFields) as refusal:
        plan_operation(fee_in_shares(*lots))

    assert refusal.value.fields == (refused,)

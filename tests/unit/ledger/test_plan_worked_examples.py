"""The leg tables of A01 and A04 (docs/accounting.md#worked-examples), from plans alone."""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import date
from decimal import Decimal, localcontext
from uuid import UUID

from src.common.decimals import LEDGER_CONTEXT
from src.common.ids import new_id
from src.ledger.core.commands import (
    Command,
    Fx,
    FxLeg,
    Interest,
    ItemisedFee,
    Transfer,
)
from src.ledger.core.movements import Holder, Movement
from src.ledger.core.posting import plan_operation

type Cell = tuple[Holder, UUID]

CURRENT = new_id()
DEPOSIT_41 = new_id()
WALLET_A = new_id()
WALLET_B = new_id()
USD = new_id()
GEL = new_id()
ETH = new_id()

A01_COMMANDS = (
    Fx(
        debit=FxLeg(CURRENT, USD, Decimal(1000), date(2026, 10, 1)),
        credit=FxLeg(CURRENT, GEL, Decimal(2700), date(2026, 10, 1)),
    ),
    Transfer(
        from_account_id=CURRENT,
        to_account_id=DEPOSIT_41,
        asset_id=GEL,
        quantity=Decimal(2000),
        sent_on=date(2026, 10, 2),
        received_on=date(2026, 10, 2),
    ),
    Interest(
        account_id=DEPOSIT_41,
        asset_id=GEL,
        net_amount=Decimal(20),
        booked_on=date(2026, 10, 31),
    ),
)

A04_SENT_ON = date(2026, 11, 3)
A04_TRANSFER = Transfer(
    from_account_id=WALLET_A,
    to_account_id=WALLET_B,
    asset_id=ETH,
    quantity=Decimal("0.400"),
    sent_on=A04_SENT_ON,
    received_on=A04_SENT_ON,
    fees=(ItemisedFee(WALLET_A, ETH, Decimal("0.005")),),
)


def legs(commands: Iterable[Command]) -> list[Movement]:
    return [leg for command in commands for leg in plan_operation(command).movements]


def balances(
    openings: Mapping[Cell, Decimal], movements: Iterable[Movement]
) -> dict[Cell, Decimal]:
    totals: defaultdict[Cell, Decimal] = defaultdict(Decimal, openings)
    with localcontext(LEDGER_CONTEXT):
        for leg in movements:
            totals[leg.holder, leg.asset_id] += leg.quantity
    return dict(totals)


def test_a01_posts_one_fx_one_transfer_and_the_interest() -> None:
    assert legs(A01_COMMANDS) == [
        Movement(CURRENT, USD, Decimal(-1000), date(2026, 10, 1), "fx_debit"),
        Movement(CURRENT, GEL, Decimal(2700), date(2026, 10, 1), "fx_credit"),
        Movement(CURRENT, GEL, Decimal(-2000), date(2026, 10, 2), "transfer_out"),
        Movement(DEPOSIT_41, GEL, Decimal(2000), date(2026, 10, 2), "transfer_in"),
        Movement(DEPOSIT_41, GEL, Decimal(20), date(2026, 10, 31), "interest"),
    ]


def test_a01_balances_on_31_october() -> None:
    openings: dict[Cell, Decimal] = {
        (CURRENT, USD): Decimal(1000),
        (CURRENT, GEL): Decimal(0),
    }

    assert balances(openings, legs(A01_COMMANDS)) == {
        (CURRENT, USD): Decimal(0),
        (CURRENT, GEL): Decimal(700),
        (DEPOSIT_41, GEL): Decimal(2020),
    }


def test_a04_posts_the_transfer_and_its_fee_leg() -> None:
    assert plan_operation(A04_TRANSFER).movements == (
        Movement(WALLET_A, ETH, Decimal("-0.400"), A04_SENT_ON, "transfer_out"),
        Movement(WALLET_B, ETH, Decimal("0.400"), A04_SENT_ON, "transfer_in"),
        Movement(WALLET_A, ETH, Decimal("-0.005"), A04_SENT_ON, "fee"),
    )


def test_a04_balances_after_the_opening() -> None:
    result = balances({(WALLET_A, ETH): Decimal(1)}, legs([A04_TRANSFER]))

    assert result == {
        (WALLET_A, ETH): Decimal("0.595"),
        (WALLET_B, ETH): Decimal("0.4"),
    }
    with localcontext(LEDGER_CONTEXT):
        total = sum(result.values(), Decimal(0))
    assert total == Decimal("0.995")

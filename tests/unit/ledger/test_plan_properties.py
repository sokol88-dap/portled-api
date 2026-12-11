"""What every plan keeps, whatever the amounts (docs/accounting.md#operation-variants)."""

from collections import defaultdict
from collections.abc import Iterable
from datetime import date, timedelta
from decimal import Decimal, localcontext
from uuid import UUID

from hypothesis import given
from hypothesis import strategies as st

from src.common.decimals import LEDGER_CONTEXT
from src.ledger.core.commands import (
    Fx,
    FxLeg,
    ItemisedFee,
    LotPortion,
    Release,
    Restrict,
    Transfer,
)
from src.ledger.core.movements import Movement
from src.ledger.core.posting import plan_operation

# The largest value of NUMERIC(38,18).
LARGEST = Decimal("99999999999999999999.999999999999999999")
# Up to three lot portions and the unattributed rest still add up to at most LARGEST.
QUARTER = Decimal("24999999999999999999.999999999999999999")


def positive_decimals(largest: Decimal) -> st.SearchStrategy[Decimal]:
    return st.integers(min_value=0, max_value=18).flatmap(
        lambda places: st.decimals(
            min_value=Decimal(1).scaleb(-places), max_value=largest, places=places
        )
    )


quantities = positive_decimals(LARGEST)
shares = positive_decimals(QUARTER)
days = st.dates(min_value=date(2000, 1, 1), max_value=date(2099, 12, 31))


@st.composite
def transfers(draw: st.DrawFn) -> Transfer:
    asset_id = draw(st.uuids())
    sent_on = draw(days)
    later = st.integers(min_value=1, max_value=60).map(
        lambda count: sent_on + timedelta(days=count)
    )
    lots = draw(
        st.lists(
            st.builds(LotPortion, st.uuids(), shares),
            max_size=3,
            unique_by=lambda portion: portion.lot_id,
        )
    )
    # The lots may leave part of the quantity unattributed, never name more of it.
    unattributed = draw(st.just(Decimal(0)) | shares if lots else quantities)
    with localcontext(LEDGER_CONTEXT):
        quantity = sum((portion.quantity for portion in lots), unattributed)
    fees = st.lists(
        st.builds(ItemisedFee, st.uuids(), st.just(asset_id) | st.uuids(), quantities),
        max_size=3,
    )
    return Transfer(
        from_account_id=draw(st.uuids()),
        to_account_id=draw(st.uuids()),
        asset_id=asset_id,
        quantity=quantity,
        sent_on=sent_on,
        received_on=draw(st.none() | st.just(sent_on) | later),
        lots=tuple(lots),
        fees=tuple(draw(fees)),
    )


def totals[K](legs: Iterable[tuple[K, Decimal]]) -> dict[K, Decimal]:
    result: defaultdict[K, Decimal] = defaultdict(Decimal)
    with localcontext(LEDGER_CONTEXT):
        for key, quantity in legs:
            result[key] += quantity
    return dict(result)


def by_asset(movements: Iterable[Movement]) -> dict[UUID, Decimal]:
    return totals((leg.asset_id, leg.quantity) for leg in movements)


@given(transfers())
def test_a_transfer_conserves_units_per_asset_not_counting_fees(
    transfer: Transfer,
) -> None:
    movements = plan_operation(transfer).movements

    moved = [leg for leg in movements if leg.role != "fee"]
    assert by_asset(moved) == {transfer.asset_id: Decimal(0)}


@given(transfers())
def test_a_transfer_conserves_every_lot(transfer: Transfer) -> None:
    movements = plan_operation(transfer).movements

    allocations = [(lot.lot, lot.quantity) for leg in movements for lot in leg.lots]
    assert totals(allocations) == {
        portion.lot_id: Decimal(0) for portion in transfer.lots
    }


@given(st.sampled_from([Restrict, Release]), st.uuids(), st.uuids(), quantities, days)
def test_restrict_and_release_conserve_units_at_the_account(
    kind: type[Restrict | Release],
    account_id: UUID,
    asset_id: UUID,
    quantity: Decimal,
    on: date,
) -> None:
    movements = plan_operation(
        kind(account_id, asset_id, quantity, on, "Pledged")
    ).movements

    assert {(leg.holder, leg.effective_on) for leg in movements} == {(account_id, on)}
    assert by_asset(movements) == {asset_id: Decimal(0)}


fx_legs = st.builds(FxLeg, st.uuids(), st.uuids(), quantities, days)
itemised_fees = st.lists(
    st.builds(ItemisedFee, st.uuids(), st.uuids(), quantities), max_size=3
)


@given(fx_legs, fx_legs, itemised_fees)
def test_fx_keeps_both_amounts(
    debit: FxLeg, credit: FxLeg, fees: list[ItemisedFee]
) -> None:
    movements = plan_operation(Fx(debit, credit, tuple(fees))).movements

    converted = [leg for leg in movements if leg.role != "fee"]
    # Decimal equality ignores the exponent: "2700.00" must not become "2700".
    assert [leg.quantity.as_tuple() for leg in converted] == [
        debit.amount.copy_negate().as_tuple(),
        credit.amount.as_tuple(),
    ]
    assert converted == [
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
    ]

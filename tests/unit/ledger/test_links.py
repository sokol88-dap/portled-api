"""Which disclosed component a separately booked charge books
(docs/accounting.md#related-operations)."""

from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest

from src.common.ids import new_id
from src.ledger.core.commands import Fee, TaxWithheld
from src.ledger.core.links import RelatedComponent, booked_component
from src.ledger.core.movements import ComponentKind

BROKER_B = new_id()
DIVIDEND = new_id()
USD = new_id()
EUR = new_id()
JUNE_3 = date(2024, 6, 3)


def withheld() -> TaxWithheld:
    """15 dollars of tax withheld from the dividend, booked on their own."""
    return TaxWithheld(BROKER_B, USD, Decimal(15), JUNE_3, DIVIDEND)


def component(
    kind: ComponentKind = "withholding",
    amount: str = "15",
    *,
    asset_id: UUID = USD,
    linked: bool = False,
) -> RelatedComponent:
    return RelatedComponent(new_id(), kind, asset_id, Decimal(amount), linked)


def test_tax_withheld_books_the_withholding_of_its_asset_and_amount() -> None:
    gross, withholding = component("gross", "100"), component("withholding", "15.00")

    assert booked_component(withheld(), [gross, withholding]) == withholding.id


def test_a_fee_books_a_fee_component() -> None:
    fee = component("fee", "2")
    charge = Fee(BROKER_B, USD, Decimal(2), JUNE_3, DIVIDEND)

    assert booked_component(charge, [component(amount="2"), fee]) == fee.id


@pytest.mark.parametrize(
    "candidate",
    [
        component("fee"),
        component(amount="14"),
        component(asset_id=EUR),
        component(linked=True),
    ],
    ids=["another-kind", "another-amount", "another-asset", "already-linked"],
)
def test_a_charge_books_no_component_that_differs_or_is_linked(
    candidate: RelatedComponent,
) -> None:
    assert booked_component(withheld(), [candidate]) is None


def test_of_equal_components_the_first_not_yet_linked_is_booked() -> None:
    first, second, third = component(linked=True), component(), component()

    assert booked_component(withheld(), [first, second, third]) == second.id

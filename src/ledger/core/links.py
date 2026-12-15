"""Which disclosed component of its related operation a separately booked charge
books (docs/accounting.md#related-operations)."""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from src.ledger.core.commands import Fee, TaxWithheld
from src.ledger.core.movements import ComponentKind


@dataclass(frozen=True, slots=True)
class RelatedComponent:
    """A component of the related operation's current revision, and whether another
    charge's current revision already books it."""

    id: UUID
    kind: ComponentKind
    asset_id: UUID
    amount: Decimal
    linked: bool


def booked_component(
    charge: Fee | TaxWithheld, components: Iterable[RelatedComponent]
) -> UUID | None:
    """The first of ``components`` the charge books: of its kind, a fee's or a
    withholding, in its asset and of its amount, and booked by no other charge yet.

    ``components`` are in the order they were written. None when no component
    matches: the charge is still linked to its operation.
    """
    kind: ComponentKind = "fee" if isinstance(charge, Fee) else "withholding"
    return next(
        (
            component.id
            for component in components
            if not component.linked
            and component.kind == kind
            and component.asset_id == charge.asset_id
            and component.amount == charge.amount
        ),
        None,
    )

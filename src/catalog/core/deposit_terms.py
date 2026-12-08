"""A deposit's contract terms, versioned by the date each takes effect."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from operator import attrgetter


@dataclass(frozen=True, slots=True)
class ExpectedPayment:
    """A contract term, such as interest due at maturity. It never posts a movement."""

    due_on: date
    amount: Decimal
    currency: str
    kind: str


@dataclass(frozen=True, slots=True)
class DepositTerms:
    """In effect from ``effective_on`` until the next version. ``None``: not stated."""

    effective_on: date
    rate: Decimal
    rate_unit: str
    maturity_on: date | None = None
    compounding: str | None = None
    top_ups: bool | None = None
    renewal: str | None = None
    early_withdrawal: str | None = None
    notes: str | None = None
    expected_payments: tuple[ExpectedPayment, ...] = ()


def terms_in_effect(versions: Iterable[DepositTerms], on: date) -> DepositTerms | None:
    """The latest version effective by ``on``. An account has one per date."""
    return max(
        (version for version in versions if version.effective_on <= on),
        key=attrgetter("effective_on"),
        default=None,
    )


def matures_between(
    terms: DepositTerms | None, start: date | None, end: date | None
) -> bool:
    """Inclusive range; a ``None`` bound is open. No stated maturity never matches."""
    if terms is None or terms.maturity_on is None:
        return False
    return (start is None or start <= terms.maturity_on) and (
        end is None or terms.maturity_on <= end
    )

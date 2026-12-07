"""A deposit's contract terms, versioned by the date each version takes effect
(docs/data-model.md#catalog)."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from operator import attrgetter


@dataclass(frozen=True, slots=True)
class ExpectedPayment:
    """A payment the contract says the deposit will make, such as A01's 80 GEL of
    interest at maturity. It is a term of the contract and never posts a
    movement: only an operation does. ``currency`` is an ISO 4217 code."""

    due_on: date
    amount: Decimal
    currency: str
    kind: str


@dataclass(frozen=True, slots=True)
class DepositTerms:
    """One version of a deposit's terms, in effect from ``effective_on`` until
    the next version takes effect. A term that is ``None`` is one the contract
    doesn't state."""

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
    """The version in effect on ``on``: the latest whose ``effective_on`` is on or
    before it. ``None`` before the first version takes effect.

    An account has at most one version per date, so the latest is never a tie.
    """
    return max(
        (version for version in versions if version.effective_on <= on),
        key=attrgetter("effective_on"),
        default=None,
    )


def matures_between(
    terms: DepositTerms | None, start: date | None, end: date | None
) -> bool:
    """Whether ``terms`` mature on a day from ``start`` to ``end``, both included.
    A bound that is ``None`` leaves its side of the range open. Without terms, or
    with terms that state no maturity, a deposit matures on no day."""
    if terms is None or terms.maturity_on is None:
        return False
    return (start is None or start <= terms.maturity_on) and (
        end is None or terms.maturity_on <= end
    )

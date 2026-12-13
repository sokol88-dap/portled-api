"""Which part of a holding can be used (docs/accounting.md#availability).

Only the ``available``, ``blocked`` and ``in_transit`` buckets are stored. A
contractual or pension restriction follows from catalog facts, so it is derived.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from typing import Literal

from src.catalog.core.deposit_terms import DepositTerms, terms_in_effect
from src.common.decimals import LEDGER_CONTEXT
from src.ledger.core.balances import StatedParts
from src.ledger.core.movements import Bucket

type Restriction = Literal["contractual", "pension"]


@dataclass(frozen=True, slots=True)
class Availability:
    """A holding split by what may be done with its units. The parts add up to it."""

    available: Decimal
    blocked: Decimal
    contractually_restricted: Decimal
    pension_restricted: Decimal
    in_transit: Decimal


@dataclass(frozen=True, slots=True)
class DerivedRestrictions:
    """What an account's kind and terms restrict on an observation's day, and at
    the end of the day asked about (``derived_restriction``)."""

    observed: Restriction | None
    as_of: Restriction | None


def derived_restriction(
    account_kind: str, terms: Iterable[DepositTerms], on: date
) -> Restriction | None:
    """What the catalog says restricts an account's units at the end of ``on``.

    A pension account's units are all restricted. A term deposit's are until it
    matures, while the terms in effect rule out early withdrawal. With no maturity
    stated, it never matures.
    """
    if account_kind == "pension":
        return "pension"
    if account_kind != "term_deposit":
        return None
    in_effect = terms_in_effect(terms, on)
    if in_effect is None or in_effect.early_withdrawal != "not_allowed":
        return None
    if in_effect.maturity_on is not None and on >= in_effect.maturity_on:
        return None
    return "contractual"


def availability_breakdown(
    stored: Mapping[Bucket, Decimal], restriction: Restriction | None
) -> Availability:
    """The reported parts of a holding, from its stored buckets.

    A restriction takes the available units. Blocked units stay blocked, so each
    unit is counted once, and a shortfall restricts nothing.
    """
    available = stored.get("available", Decimal(0))
    restricted = Decimal(0)
    if restriction is not None:
        restricted = max(available, Decimal(0))
    with localcontext(LEDGER_CONTEXT):
        unrestricted = available - restricted
    return Availability(
        available=unrestricted,
        blocked=stored.get("blocked", Decimal(0)),
        contractually_restricted=(
            restricted if restriction == "contractual" else Decimal(0)
        ),
        pension_restricted=restricted if restriction == "pension" else Decimal(0),
        in_transit=stored.get("in_transit", Decimal(0)),
    )


def observed_availability(
    quantity: Decimal,
    stated: StatedParts,
    account_kind: str,
    derived: DerivedRestrictions,
) -> Availability:
    """A snapshot-mode holding split as its observation states it.

    A breakdown that leaves out one part says it too (``StatedParts.completed``).
    Units stated blocked or in transit stay so. An observation that says what is
    available or restricted says the rest too: units it doesn't call available
    are restricted, pension-restricted at a pension account and contractually
    restricted at any other. When it says both, each stays as stated, and units
    it calls neither, nor places elsewhere, count as blocked: they can't be used.
    That split was true on its day: when what the account's kind and terms
    restrict has changed since, they decide the rest on the day asked about, as
    they do when the observation says neither.
    """
    stated = stated.completed(quantity)
    blocked = stated.blocked or Decimal(0)
    in_transit = stated.in_transit or Decimal(0)
    unchanged = derived.observed == derived.as_of
    with localcontext(LEDGER_CONTEXT):
        rest = quantity - blocked - in_transit
        if unchanged and stated.available is not None:
            available = stated.available
            restricted = (
                rest - available if stated.restricted is None else stated.restricted
            )
            blocked += rest - available - restricted
        elif unchanged and stated.restricted is not None:
            restricted = stated.restricted
            available = rest - restricted
        else:
            return availability_breakdown(
                {"available": rest, "blocked": blocked, "in_transit": in_transit},
                derived.as_of,
            )
    pension = account_kind == "pension"
    return Availability(
        available=available,
        blocked=blocked,
        contractually_restricted=Decimal(0) if pension else restricted,
        pension_restricted=restricted if pension else Decimal(0),
        in_transit=in_transit,
    )

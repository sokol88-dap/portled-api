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

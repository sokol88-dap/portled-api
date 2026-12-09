"""Where a correction's effects begin (docs/accounting.md#corrections)."""

from collections.abc import Iterable
from datetime import date
from itertools import chain

from src.ledger.core.movements import Movement


def earliest_changed_date(
    old: Iterable[Movement], new: Iterable[Movement]
) -> date | None:
    """The first day a correction can change: the earliest date of either revision.

    None when neither has a movement, as in voiding a voided operation: no balance
    changes, so there is nothing to check again.
    """
    return min((movement.effective_on for movement in chain(old, new)), default=None)

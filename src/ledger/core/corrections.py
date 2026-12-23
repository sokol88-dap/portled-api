"""Which revision a correction may replace, and where its effects begin
(docs/accounting.md#corrections)."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from itertools import chain
from typing import Literal

from src.common.errors import STALE_REVISION
from src.ledger.core.commands import Command
from src.ledger.core.movements import Movement

type RevisionKind = Literal["original", "replace", "void"]


@dataclass(frozen=True, slots=True)
class Correction:
    """A new revision of an operation, written against ``expected_revision``. Its
    ``replacement`` states the operation's facts anew, or None voids it."""

    expected_revision: int
    reason: str
    replacement: Command | None


class StaleRevision(Exception):
    """The change was written against a revision that isn't current: of an operation,
    or of an import under review."""

    def __init__(self, current_revision: int) -> None:
        super().__init__(STALE_REVISION)
        self.current_revision = current_revision


def refuse_stale_revision(*, expected: int, current: int) -> None:
    """Refuse a change of any revision but the current one, behind it or ahead."""
    if expected != current:
        raise StaleRevision(current)


def earliest_changed_date(
    old: Iterable[Movement], new: Iterable[Movement]
) -> date | None:
    """The first day a correction can change: the earliest date of either revision.

    None when neither has a movement, as in voiding a voided operation: no balance
    changes, so there is nothing to check again.
    """
    return min((movement.effective_on for movement in chain(old, new)), default=None)

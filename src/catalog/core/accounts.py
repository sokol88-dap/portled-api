"""Rules about an owner's accounts (docs/api.md#catalog-and-settings)."""

from datetime import date
from typing import Final
from uuid import UUID

KINDS_WITHOUT_INSTITUTION: Final = frozenset({"wallet", "pension"})


def may_record_institution(kind: str, current: UUID | None, new: UUID) -> bool:
    """Only a pension's unknown provider may be recorded later. Resending is allowed."""
    return new == current or (kind == "pension" and current is None)


def has_deposit_terms(kind: str) -> bool:
    """Only a term deposit (spec §3): terms would give another account a maturity."""
    return kind == "term_deposit"


def status_on(closed_on: date | None, day: date) -> str:
    """A business day is taken whole: an account is closed on its closing day."""
    return "open" if closed_on is None or day < closed_on else "closed"

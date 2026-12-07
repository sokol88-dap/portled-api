"""Rules about an owner's accounts (docs/api.md#catalog-and-settings)."""

from datetime import date
from typing import Final
from uuid import UUID

# A self-custody wallet has no institution, and a pension account's provider may
# not be known yet. Every other account is held at an institution.
KINDS_WITHOUT_INSTITUTION: Final = frozenset({"wallet", "pension"})


def may_record_institution(kind: str, current: UUID | None, new: UUID) -> bool:
    """Whether an account of ``kind`` held at ``current`` may be given ``new`` as
    its institution once it is open.

    Only a pension account's provider can be recorded later, when it becomes
    known. Every other account stays where it was opened. Sending the institution
    an account already has changes nothing, so it is allowed.
    """
    return new == current or (kind == "pension" and current is None)


def has_deposit_terms(kind: str) -> bool:
    """Whether an account of ``kind`` has deposit terms. Only a term deposit
    does (spec §3): terms would give any other account a maturity, and a version
    is never removed."""
    return kind == "term_deposit"


def status_on(closed_on: date | None, day: date) -> str:
    """An account's status on ``day``: ``open`` before its closing day, and
    ``closed`` from that day on. A business day is taken whole, so an account is
    closed on the day it closes."""
    return "open" if closed_on is None or day < closed_on else "closed"

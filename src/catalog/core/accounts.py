"""Rules about an owner's accounts (docs/api.md#catalog-and-settings)."""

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

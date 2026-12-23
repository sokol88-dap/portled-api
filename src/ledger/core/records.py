"""The owner's recorded facts that a statement's items are compared with, as the
ledger's queries read them."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from src.ledger.core.commands import OperationType
from src.ledger.core.movements import Role


@dataclass(frozen=True, slots=True)
class SearchedQuantity:
    """A signed quantity of an asset at an account, to look for from ``first_day``
    to ``last_day``."""

    account_id: UUID
    asset_id: UUID
    quantity: Decimal
    first_day: date
    last_day: date


@dataclass(frozen=True, slots=True)
class RecordedLeg:
    """A current leg of an active operation. ``account_id`` is ``None`` for a leg
    of the transfer's transit holder."""

    operation_id: UUID
    account_id: UUID | None
    asset_id: UUID
    quantity: Decimal
    effective_on: date
    role: Role
    # Tells apart two legs that move the same quantity, such as two equal fees.
    leg_no: int
    operation_type: OperationType


@dataclass(frozen=True, slots=True)
class SourceRef:
    """The external ID a source system gives an operation at an account."""

    operation_id: UUID
    account_id: UUID
    external_id: str


@dataclass(frozen=True, slots=True)
class PendingTransfer:
    """A transfer that was sent and whose receipt isn't recorded."""

    operation_id: UUID
    revision: int
    from_account_id: UUID
    to_account_id: UUID
    asset_id: UUID
    quantity: Decimal
    sent_on: date


@dataclass(frozen=True, slots=True)
class RecordedSnapshot:
    """An active balance snapshot."""

    id: UUID
    account_id: UUID
    asset_id: UUID
    quantity: Decimal
    observed_on: date

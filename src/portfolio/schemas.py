"""Wire models of the portfolio endpoints (docs/api.md#ledger-and-portfolio)."""

from uuid import UUID

from pydantic import BaseModel

from src.api.schemas import AccountHolder, Date, DecimalStr, RequestModel
from src.ledger.core.balances import HistoryStatus


class PositionQuery(RequestModel):
    """The day whose end the positions are taken at, and optional filters. A
    filter left out matches every account or asset."""

    as_of: Date
    account_id: UUID | None = None
    asset_id: UUID | None = None


class Position(BaseModel):
    """A native quantity of one asset at one account. ``quantity`` is ``null``
    before the account's history starts."""

    holder: AccountHolder
    asset_id: UUID
    quantity: DecimalStr | None
    history_status: HistoryStatus


class Positions(BaseModel):
    as_of: Date
    positions: list[Position]

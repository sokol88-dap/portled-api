"""Queries on the catalog tables."""

from sqlalchemy import insert
from sqlalchemy.orm import Session

from src.catalog.core.settings import OwnerSettings
from src.catalog.tables import owner_settings
from src.common.ids import OwnerId


def insert_owner_settings(
    session: Session, owner: OwnerId, settings: OwnerSettings
) -> None:
    """Insert ``owner``'s settings row. The session must be in ``owner``'s context."""
    session.execute(
        insert(owner_settings).values(
            owner_id=owner,
            display_currency=settings.display_currency,
            goal_currency=settings.goal_currency,
            spending_currency=settings.spending_currency,
            spending_country=settings.spending_country,
        )
    )

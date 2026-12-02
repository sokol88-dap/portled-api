"""Queries on the catalog tables."""

from collections.abc import Sequence

from sqlalchemy import Table, insert, select
from sqlalchemy.orm import Session

from src.catalog.core.settings import OwnerSettings
from src.catalog.tables import owner_settings, ref_countries, ref_currencies
from src.common.ids import OwnerId


def missing_codes(session: Session, settings: OwnerSettings) -> list[str]:
    """The codes in ``settings`` that their ISO list doesn't hold, currencies first.

    The foreign keys would reject them too, but on a table with row-level security
    PostgreSQL leaves the value out of the error, so it couldn't be named.
    """
    currencies = [
        settings.display_currency,
        settings.goal_currency,
        settings.spending_currency,
    ]
    return _missing(session, ref_currencies, currencies) + _missing(
        session, ref_countries, [settings.spending_country]
    )


def _missing(
    session: Session, codes_table: Table, codes: Sequence[str | None]
) -> list[str]:
    """The given codes that ``codes_table`` doesn't hold, in the order given."""
    given = [code for code in codes if code is not None]
    column = codes_table.c.code
    known = set(session.scalars(select(column).where(column.in_(given))))
    return [code for code in given if code not in known]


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

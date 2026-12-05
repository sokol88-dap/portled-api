"""Queries on the catalog tables. Each one runs in the session owner's context,
whose row policy hides every other owner's rows."""

from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import Row, func, insert, select, update
from sqlalchemy.orm import Session

from src.catalog.core.settings import OwnerSettings
from src.catalog.tables import (
    account_currencies,
    accounts,
    institutions,
    owner_settings,
)
from src.common.ids import OwnerId


@dataclass(frozen=True, slots=True)
class Institution:
    """An institution of the owner's catalog. ``country`` is an ISO 3166-1
    alpha-2 code."""

    id: UUID
    name: str
    type: str
    country: str


@dataclass(frozen=True, slots=True)
class InstitutionChanges:
    """The fields to set. ``None`` keeps a field as it is."""

    name: str | None = None
    type: str | None = None
    country: str | None = None


@dataclass(frozen=True, slots=True)
class Account:
    """An account of the owner's catalog. ``currencies`` are ISO 4217 codes, in
    alphabetical order."""

    id: UUID
    institution_id: UUID | None
    kind: str
    label: str
    tracking_mode: str
    custody_country: str | None
    opened_on: date | None
    closed_on: date | None
    currencies: tuple[str, ...]

    @property
    def status(self) -> str:
        """``open`` until the account has a closing date, then ``closed``. The
        status filter of ``list_accounts`` follows the same rule."""
        return "open" if self.closed_on is None else "closed"


@dataclass(frozen=True, slots=True)
class AccountChanges:
    """The fields to set. ``None`` keeps a field as it is."""

    label: str | None = None
    closed_on: date | None = None
    institution_id: UUID | None = None


_INSTITUTIONS = select(
    institutions.c.id,
    institutions.c.name,
    institutions.c.type,
    institutions.c.country_code,
)

# NULL for an account with no currencies.
_CURRENCIES = (
    select(func.array_agg(account_currencies.c.currency_code))
    .where(account_currencies.c.account_id == accounts.c.id)
    .scalar_subquery()
)
_ACCOUNTS = select(
    accounts.c.id,
    accounts.c.institution_id,
    accounts.c.kind,
    accounts.c.label,
    accounts.c.tracking_mode,
    accounts.c.custody_country,
    accounts.c.opened_on,
    accounts.c.closed_on,
    _CURRENCIES.label("currencies"),
)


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


def insert_institution(
    session: Session, owner: OwnerId, institution: Institution
) -> None:
    session.execute(
        insert(institutions).values(
            owner_id=owner,
            id=institution.id,
            name=institution.name,
            type=institution.type,
            country_code=institution.country,
        )
    )


def find_institution(session: Session, institution_id: UUID) -> Institution | None:
    row = session.execute(
        _INSTITUTIONS.where(institutions.c.id == institution_id)
    ).one_or_none()
    return None if row is None else _institution(row)


def list_institutions(
    session: Session, country: str | None, type_: str | None
) -> list[Institution]:
    """The institutions in ``country`` and of ``type_``, either one ``None`` for
    any, oldest first."""
    query = _INSTITUTIONS.order_by(institutions.c.id)
    if country is not None:
        query = query.where(institutions.c.country_code == country)
    if type_ is not None:
        query = query.where(institutions.c.type == type_)
    return [_institution(row) for row in session.execute(query)]


def update_institution(
    session: Session, institution_id: UUID, changes: InstitutionChanges
) -> Institution | None:
    """Apply ``changes`` and return the institution as it is now, or ``None`` if
    the owner has no such institution."""
    values = {
        column: value
        for column, value in (
            (institutions.c.name, changes.name),
            (institutions.c.type, changes.type),
            (institutions.c.country_code, changes.country),
        )
        if value is not None
    }
    if values:
        session.execute(
            update(institutions)
            .where(institutions.c.id == institution_id)
            .values(values)
        )
    return find_institution(session, institution_id)


def insert_account(session: Session, owner: OwnerId, account: Account) -> None:
    session.execute(
        insert(accounts).values(
            owner_id=owner,
            id=account.id,
            institution_id=account.institution_id,
            kind=account.kind,
            label=account.label,
            tracking_mode=account.tracking_mode,
            custody_country=account.custody_country,
            opened_on=account.opened_on,
            closed_on=account.closed_on,
        )
    )
    if account.currencies:
        session.execute(
            insert(account_currencies),
            [
                {"owner_id": owner, "account_id": account.id, "currency_code": code}
                for code in account.currencies
            ],
        )


def find_account(session: Session, account_id: UUID) -> Account | None:
    row = session.execute(_ACCOUNTS.where(accounts.c.id == account_id)).one_or_none()
    return None if row is None else _account(row)


def list_accounts(
    session: Session, institution_id: UUID | None, kind: str | None, status: str | None
) -> list[Account]:
    """The accounts at ``institution_id``, of ``kind`` and with ``status``, each
    one ``None`` for any, oldest first."""
    query = _ACCOUNTS.order_by(accounts.c.id)
    if institution_id is not None:
        query = query.where(accounts.c.institution_id == institution_id)
    if kind is not None:
        query = query.where(accounts.c.kind == kind)
    if status is not None:
        is_open = accounts.c.closed_on.is_(None)
        query = query.where(is_open if status == "open" else ~is_open)
    return [_account(row) for row in session.execute(query)]


def update_account(
    session: Session, account_id: UUID, changes: AccountChanges
) -> Account | None:
    """Apply ``changes`` and return the account as it is now, or ``None`` if the
    owner has no such account."""
    values = {
        column: value
        for column, value in (
            (accounts.c.label, changes.label),
            (accounts.c.closed_on, changes.closed_on),
            (accounts.c.institution_id, changes.institution_id),
        )
        if value is not None
    }
    if values:
        session.execute(
            update(accounts).where(accounts.c.id == account_id).values(values)
        )
    return find_account(session, account_id)


# The columns of a Core table are untyped, so a row's values are Any.
def _institution(row: Row[*tuple[Any, ...]]) -> Institution:
    return Institution(
        id=row.id, name=row.name, type=row.type, country=row.country_code
    )


def _account(row: Row[*tuple[Any, ...]]) -> Account:
    return Account(
        id=row.id,
        institution_id=row.institution_id,
        kind=row.kind,
        label=row.label,
        tracking_mode=row.tracking_mode,
        custody_country=row.custody_country,
        opened_on=row.opened_on,
        closed_on=row.closed_on,
        currencies=tuple(sorted(row.currencies or ())),
    )

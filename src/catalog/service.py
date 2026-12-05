"""The owner's institutions and accounts (docs/api.md#catalog-and-settings).

Each use case runs in the caller's owner transaction, whose row policy hides
every other owner's rows. Another owner's record is therefore found nowhere,
and a reference to one breaks a composite foreign key: both are ``NotFound``,
as a record that doesn't exist is (docs/security.md#status-code-semantics).
"""

from collections.abc import Generator
from contextlib import contextmanager
from uuid import UUID

from psycopg.errors import ForeignKeyViolation
from sqlalchemy.exc import IntegrityError

from src.catalog import repository, schemas
from src.common.errors import (
    UNKNOWN_COUNTRY,
    UNKNOWN_CURRENCY,
    InvalidField,
    NotFound,
)
from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork


def list_institutions(
    uow: UnitOfWork, owner: OwnerId, filters: schemas.InstitutionFilters
) -> list[repository.Institution]:
    with uow.owner_transaction(owner) as session:
        return repository.list_institutions(session, filters.country, filters.type)


def create_institution(
    uow: UnitOfWork, owner: OwnerId, new: schemas.NewInstitution
) -> repository.Institution:
    institution = repository.Institution(
        id=new_id(), name=new.name, type=new.type, country=new.country
    )
    with _unknown_references_refused(), uow.owner_transaction(owner) as session:
        repository.insert_institution(session, owner, institution)
    return institution


def get_institution(
    uow: UnitOfWork, owner: OwnerId, institution_id: UUID
) -> repository.Institution:
    with uow.owner_transaction(owner) as session:
        institution = repository.find_institution(session, institution_id)
    if institution is None:
        raise NotFound()
    return institution


def change_institution(
    uow: UnitOfWork,
    owner: OwnerId,
    institution_id: UUID,
    changes: schemas.InstitutionChanges,
) -> repository.Institution:
    # model_dump leaves out the fields the request left out.
    given = repository.InstitutionChanges(**changes.model_dump())
    with _unknown_references_refused(), uow.owner_transaction(owner) as session:
        institution = repository.update_institution(session, institution_id, given)
    if institution is None:
        raise NotFound()
    return institution


def list_accounts(
    uow: UnitOfWork, owner: OwnerId, filters: schemas.AccountFilters
) -> list[repository.Account]:
    with uow.owner_transaction(owner) as session:
        return repository.list_accounts(
            session, filters.institution_id, filters.kind, filters.status
        )


def create_account(
    uow: UnitOfWork, owner: OwnerId, new: schemas.NewAccount
) -> repository.Account:
    account = repository.Account(
        id=new_id(),
        institution_id=new.institution_id,
        kind=new.kind,
        label=new.label,
        tracking_mode=new.tracking_mode,
        custody_country=new.custody_country,
        opened_on=new.opened_on,
        closed_on=None,
        currencies=tuple(sorted(new.currencies)),
    )
    with _unknown_references_refused(), uow.owner_transaction(owner) as session:
        repository.insert_account(session, owner, account)
    return account


def get_account(
    uow: UnitOfWork, owner: OwnerId, account_id: UUID
) -> repository.Account:
    with uow.owner_transaction(owner) as session:
        account = repository.find_account(session, account_id)
    if account is None:
        raise NotFound()
    return account


def change_account(
    uow: UnitOfWork, owner: OwnerId, account_id: UUID, changes: schemas.AccountChanges
) -> repository.Account:
    """Change the account's label, closing date or institution. Its ID stays the
    same, so its history stays with it."""
    # model_dump leaves out the fields the request left out.
    given = repository.AccountChanges(**changes.model_dump())
    with _unknown_references_refused(), uow.owner_transaction(owner) as session:
        account = repository.update_account(session, account_id, given)
    if account is None:
        raise NotFound()
    return account


@contextmanager
def _unknown_references_refused() -> Generator[None]:
    """Answer a write that names a record or a code the database doesn't hold
    for the owner with the caller's error, once the transaction has rolled
    back."""
    try:
        yield
    except IntegrityError as error:
        refusal = _refusal(error)
        if refusal is None:
            raise
        raise refusal from None


def _refusal(error: IntegrityError) -> Exception | None:
    """What a broken foreign key, named by the naming convention in db/base.py,
    means to the caller."""
    cause = error.orig
    if not isinstance(cause, ForeignKeyViolation):
        return None
    match cause.diag.constraint_name:
        case "fk_accounts_owner_id_institution_id_institutions":
            return NotFound()
        case "fk_institutions_country_code_ref_countries":
            return InvalidField("country", UNKNOWN_COUNTRY)
        case "fk_accounts_custody_country_ref_countries":
            return InvalidField("custody_country", UNKNOWN_COUNTRY)
        case "fk_account_currencies_currency_code_ref_currencies":
            return InvalidField("currencies", UNKNOWN_CURRENCY)
        case _:
            return None

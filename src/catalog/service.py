"""The owner's institutions, accounts and assets
(docs/api.md#catalog-and-settings).

Each use case runs in the caller's owner transaction, whose row policy hides
every other owner's rows. Another owner's record is therefore found nowhere,
and a reference to one breaks a composite foreign key: both are ``NotFound``,
as a record that doesn't exist is (docs/security.md#status-code-semantics).
"""

from collections.abc import Generator, Iterable, Sequence
from contextlib import contextmanager
from dataclasses import replace
from uuid import UUID

from psycopg.errors import CheckViolation, ForeignKeyViolation
from pydantic import MISSING
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.catalog import repository, schemas
from src.catalog.core.accounts import may_record_institution
from src.catalog.core.identifiers import search_forms
from src.common.errors import (
    CLOSED_BEFORE_OPENED,
    INSTITUTION_CHANGE_FORBIDDEN,
    UNKNOWN_COUNTRY,
    UNKNOWN_CURRENCY,
    AssetIdentifierExists,
    InvalidField,
    InvalidFields,
    NotFound,
)
from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork


def list_institutions(
    uow: UnitOfWork, owner: OwnerId, filters: schemas.InstitutionFilters
) -> list[repository.Institution]:
    with uow.owner_transaction(owner) as session:
        if filters.country is not None and not repository.country_exists(
            session, filters.country
        ):
            raise InvalidField("country", UNKNOWN_COUNTRY)
        return repository.list_institutions(session, filters.country, filters.type)


def create_institution(
    uow: UnitOfWork, owner: OwnerId, new: schemas.NewInstitution
) -> repository.Institution:
    institution = repository.Institution(
        id=new_id(), name=new.name, type=new.type, country=new.country
    )
    with _database_refusals(), uow.owner_transaction(owner) as session:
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
    with _database_refusals(), uow.owner_transaction(owner) as session:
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
    """Open the account. Each of its currencies gets the owner's fiat asset, if
    the owner has none yet."""
    account = repository.Account(
        id=new_id(),
        institution_id=new.institution_id,
        kind=new.kind,
        label=new.label,
        tracking_mode=new.tracking_mode,
        custody_country=new.custody_country,
        opened_on=new.opened_on,
        closed_on=None,
        currencies=tuple(sorted(set(new.currencies))),
    )
    with _database_refusals(), uow.owner_transaction(owner) as session:
        _ensure_fiat_assets(session, owner, new.currencies)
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
    """Change the account's label, closing date or pension provider. Its ID stays
    the same, so its history stays with it."""
    with _database_refusals(), uow.owner_transaction(owner) as session:
        account = repository.find_account(session, account_id, for_update=True)
        if account is None:
            raise NotFound()
        # model_dump leaves out the fields the request left out.
        changed = replace(account, **changes.model_dump())
        if changed.institution_id is not None and not may_record_institution(
            account.kind, account.institution_id, changed.institution_id
        ):
            raise InvalidField("institution_id", INSTITUTION_CHANGE_FORBIDDEN)
        if changed != account:
            repository.update_account(session, changed)
    return changed


def list_assets(
    uow: UnitOfWork, owner: OwnerId, filters: schemas.AssetFilters
) -> list[repository.Asset]:
    identifier = (
        None if filters.identifier is None else search_forms(filters.identifier)
    )
    with uow.owner_transaction(owner) as session:
        return repository.list_assets(
            session, filters.asset_class, filters.q, identifier
        )


def create_asset(
    uow: UnitOfWork, owner: OwnerId, new: schemas.NewAsset
) -> repository.Asset:
    """Register a security or a cryptoasset. Its name is never compared with
    another asset's: only an identifier makes two records one asset."""
    asset = repository.Asset(
        id=new_id(),
        asset_class=new.asset_class,
        name=new.name,
        fiat_code=None,
        identifiers=_distinct(new.identifiers),
    )
    with uow.owner_transaction(owner) as session:
        repository.lock_identifiers(session, owner)
        repository.insert_asset(session, owner, asset)
        _register_identifiers(session, owner, asset)
    return asset


def get_asset(uow: UnitOfWork, owner: OwnerId, asset_id: UUID) -> repository.Asset:
    with uow.owner_transaction(owner) as session:
        asset = repository.find_asset(session, asset_id)
    if asset is None:
        raise NotFound()
    return asset


def change_asset(
    uow: UnitOfWork, owner: OwnerId, asset_id: UUID, changes: schemas.AssetChanges
) -> repository.Asset:
    """Rename the asset, or replace its identifiers. Its ID stays the same."""
    with uow.owner_transaction(owner) as session:
        if changes.identifiers is not MISSING:
            repository.lock_identifiers(session, owner)
        asset = repository.find_asset(session, asset_id, for_update=True)
        if asset is None:
            raise NotFound()
        changed = replace(
            asset,
            name=asset.name if changes.name is MISSING else changes.name,
            identifiers=asset.identifiers
            if changes.identifiers is MISSING
            else _distinct(changes.identifiers),
        )
        if changed.name != asset.name:
            repository.rename_asset(session, asset_id, changed.name)
        if changed.identifiers != asset.identifiers:
            repository.delete_identifiers(session, asset_id)
            _register_identifiers(session, owner, changed)
    return changed


def _ensure_fiat_assets(
    session: Session, owner: OwnerId, currencies: Sequence[str]
) -> None:
    """Make sure the owner has the fiat asset of each currency. A code that the
    ISO 4217 list doesn't hold is refused by its place in ``currencies``."""
    assets = repository.ensure_fiat_assets(session, owner, currencies)
    unknown = [
        (f"currencies.{index}", UNKNOWN_CURRENCY)
        for index, code in enumerate(currencies)
        if code not in assets
    ]
    if unknown:
        raise InvalidFields(*unknown)


def _distinct(
    sent: Iterable[schemas.AssetIdentifier],
) -> tuple[repository.Identifier, ...]:
    """The identifiers sent, each once, in the order an asset keeps them. They
    arrive in canonical form, so one identifier written two ways is the same one
    twice."""
    return tuple(
        sorted(
            {repository.Identifier(**identifier.model_dump()) for identifier in sent}
        )
    )


def _register_identifiers(
    session: Session, owner: OwnerId, asset: repository.Asset
) -> None:
    """Give ``asset`` its identifiers, unless another asset has one of them."""
    holder = repository.insert_identifiers(session, owner, asset.id, asset.identifiers)
    if holder is not None:
        raise AssetIdentifierExists(holder)


@contextmanager
def _database_refusals() -> Generator[None]:
    """Answer a write that the database refuses, because it names a record or a
    code the owner doesn't have or breaks a rule about stored dates, with the
    caller's error, once the transaction has rolled back."""
    try:
        yield
    except IntegrityError as error:
        refusal = _refusal(error)
        if refusal is None:
            raise
        raise refusal from None


def _refusal(error: IntegrityError) -> Exception | None:
    """What a broken constraint, named by the naming convention in db/base.py,
    means to the caller."""
    cause = error.orig
    if not isinstance(cause, ForeignKeyViolation | CheckViolation):
        return None
    match cause.diag.constraint_name:
        case "fk_accounts_owner_id_institution_id_institutions":
            return NotFound()
        case "fk_institutions_country_code_ref_countries":
            return InvalidField("country", UNKNOWN_COUNTRY)
        case "fk_accounts_custody_country_ref_countries":
            return InvalidField("custody_country", UNKNOWN_COUNTRY)
        case "ck_accounts_closed_on":
            return InvalidField("closed_on", CLOSED_BEFORE_OPENED)
        case _:
            return None

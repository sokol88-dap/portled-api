"""Catalog use cases, each in the caller's owner transaction.

Another owner's record is invisible and a reference to one breaks a composite
foreign key, so both are ``NotFound``, like a missing record.
"""

from collections.abc import Collection, Iterable, Sequence
from dataclasses import replace
from datetime import date
from uuid import UUID

from pydantic import MISSING
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.catalog import repository, schemas
from src.catalog.core.accounts import (
    closing_day_refusal,
    has_deposit_terms,
    may_record_institution,
    opening_day_refusal,
    status_on,
)
from src.catalog.core.deposit_terms import (
    DepositTerms,
    ExpectedPayment,
    matures_between,
    terms_in_effect,
)
from src.catalog.core.identifiers import search_forms
from src.catalog.core.settings import OwnerSettings
from src.common.errors import (
    CLOSED_BEFORE_OPENED,
    INSTITUTION_CHANGE_FORBIDDEN,
    NOT_A_TERM_DEPOSIT,
    UNKNOWN_COUNTRY,
    UNKNOWN_CURRENCY,
    AssetIdentifierExists,
    InvalidField,
    InvalidFields,
    NotFound,
)
from src.common.ids import OwnerId, new_id
from src.db.errors import (
    CHECK_VIOLATION,
    FOREIGN_KEY_VIOLATION,
    refused_writes,
    sqlstate,
    violated_constraint,
)
from src.db.uow import UnitOfWork
from src.ledger import repository as ledger
from src.ledger.core.commands import ImportSource


async def list_institutions(
    uow: UnitOfWork, owner: OwnerId, filters: schemas.InstitutionFilters
) -> list[repository.Institution]:
    async with uow.owner_transaction(owner) as session:
        if filters.country is not None and not await repository.country_exists(
            session, filters.country
        ):
            raise InvalidField("country", UNKNOWN_COUNTRY)
        return await repository.list_institutions(
            session, filters.country, filters.type
        )


async def create_institution(
    uow: UnitOfWork, owner: OwnerId, new: schemas.NewInstitution
) -> repository.Institution:
    institution = repository.Institution(
        id=new_id(), name=new.name, type=new.type, country=new.country
    )
    async with refused_writes(_refusal), uow.owner_transaction(owner) as session:
        await repository.insert_institution(session, owner, institution)
    return institution


async def get_institution(
    uow: UnitOfWork, owner: OwnerId, institution_id: UUID
) -> repository.Institution:
    async with uow.owner_transaction(owner) as session:
        institution = await repository.find_institution(session, institution_id)
    if institution is None:
        raise NotFound()
    return institution


async def change_institution(
    uow: UnitOfWork,
    owner: OwnerId,
    institution_id: UUID,
    changes: schemas.InstitutionChanges,
) -> repository.Institution:
    # model_dump leaves out the fields the request left out.
    given = repository.InstitutionChanges(**changes.model_dump())
    async with refused_writes(_refusal), uow.owner_transaction(owner) as session:
        institution = await repository.update_institution(
            session, institution_id, given
        )
    if institution is None:
        raise NotFound()
    return institution


async def list_accounts(
    uow: UnitOfWork, owner: OwnerId, filters: schemas.AccountFilters, today: date
) -> list[repository.Account]:
    """Status and maturity filters apply to each account as shown for ``today``."""
    async with uow.owner_transaction(owner) as session:
        found = await repository.list_accounts(
            session, filters.institution_id, filters.kind
        )
    shown = [_on(account, today) for account in found]
    return [
        account
        for account in shown
        if (filters.status is None or account.status == filters.status)
        and (
            (filters.maturity_from is None and filters.maturity_to is None)
            or matures_between(
                account.terms, filters.maturity_from, filters.maturity_to
            )
        )
    ]


async def create_account(
    uow: UnitOfWork, owner: OwnerId, new: schemas.NewAccount, today: date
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
        allow_negative=new.allow_negative,
        currencies=tuple(sorted(set(new.currencies))),
    )
    async with refused_writes(_refusal), uow.owner_transaction(owner) as session:
        await _ensure_fiat_assets(session, owner, new.currencies)
        await repository.insert_account(session, owner, account)
    return _on(account, today)


async def get_account(
    uow: UnitOfWork, owner: OwnerId, account_id: UUID, on: date
) -> repository.Account:
    async with uow.owner_transaction(owner) as session:
        account = _found(await repository.find_account(session, account_id))
    return _on(account, on)


async def change_account(
    uow: UnitOfWork,
    owner: OwnerId,
    account_id: UUID,
    changes: schemas.AccountChanges,
    today: date,
) -> repository.Account:
    async with refused_writes(_refusal), uow.owner_transaction(owner) as session:
        account = _found(
            await repository.find_account(session, account_id, for_update=True)
        )
        if changes.terms is not MISSING:
            _refuse_terms_of_another_kind(account)
        changed = replace(account, **changes.model_dump(exclude={"terms"}))
        if changed.institution_id is not None and not may_record_institution(
            account.kind, account.institution_id, changed.institution_id
        ):
            raise InvalidField("institution_id", INSTITUTION_CHANGE_FORBIDDEN)
        if changes.opened_on is not MISSING:
            first_leg_on, _ = await ledger.leg_days(session, account_id)
            first_snapshot_on, _ = await ledger.snapshot_days(session, account_id)
            refusal = opening_day_refusal(
                changes.opened_on, changed.closed_on, first_leg_on, first_snapshot_on
            )
            if refusal is not None:
                raise InvalidField("opened_on", refusal)
        if changed != account:
            await repository.update_account(session, changed)
        if changes.closed_on is not MISSING:
            # After the update, so the CHECK names a closing before the opening
            # day as such: every leg falls on or after the opening day.
            _, last_leg_on = await ledger.leg_days(session, account_id)
            _, last_snapshot_on = await ledger.snapshot_days(session, account_id)
            refusal = closing_day_refusal(
                changes.closed_on, last_leg_on, last_snapshot_on
            )
            if refusal is not None:
                raise InvalidField("closed_on", refusal)
        if changes.terms is not MISSING:
            await add_terms_version(
                session, owner, account, _deposit_terms(changes.terms)
            )
            changed = _found(await repository.find_account(session, account_id))
    return _on(changed, today)


async def list_currencies(uow: UnitOfWork, owner: OwnerId) -> list[repository.Currency]:
    async with uow.owner_transaction(owner) as session:
        return await repository.list_currencies(session)


async def list_countries(uow: UnitOfWork, owner: OwnerId) -> list[repository.Country]:
    async with uow.owner_transaction(owner) as session:
        return await repository.list_countries(session)


async def get_settings(uow: UnitOfWork, owner: OwnerId) -> OwnerSettings:
    async with uow.owner_transaction(owner) as session:
        return await repository.find_owner_settings(session, owner)


async def change_settings(
    uow: UnitOfWork, owner: OwnerId, changes: schemas.SettingsChanges
) -> OwnerSettings:
    """Refuse every unknown code at once, changing nothing."""
    given = repository.SettingsChanges(**changes.model_dump())
    currencies = [
        (name, code)
        for name, code in (
            ("display_currency", given.display_currency),
            ("goal_currency", given.goal_currency),
            ("spending_currency", given.spending_currency),
        )
        if code is not None
    ]
    async with uow.owner_transaction(owner) as session:
        refused = await _unknown_currencies(session, currencies)
        if given.spending_country is not None and not await repository.country_exists(
            session, given.spending_country
        ):
            refused.append(("spending_country", UNKNOWN_COUNTRY))
        if refused:
            raise InvalidFields(*refused)
        return await repository.update_owner_settings(session, owner, given)


async def list_assets(
    uow: UnitOfWork, owner: OwnerId, filters: schemas.AssetFilters
) -> list[repository.Asset]:
    identifier = (
        None if filters.identifier is None else search_forms(filters.identifier)
    )
    async with uow.owner_transaction(owner) as session:
        return await repository.list_assets(
            session, filters.asset_class, filters.q, identifier
        )


async def create_asset(
    uow: UnitOfWork, owner: OwnerId, new: schemas.NewAsset
) -> repository.Asset:
    """Only an identifier, never a name, makes two records one asset."""
    asset = repository.Asset(
        id=new_id(),
        asset_class=new.asset_class,
        name=new.name,
        fiat_code=None,
        identifiers=_distinct(new.identifiers),
    )
    async with uow.owner_transaction(owner) as session:
        await repository.lock_identifiers(session, owner)
        await repository.insert_asset(session, owner, asset)
        await _register_identifiers(session, owner, asset)
    return asset


async def get_asset(
    uow: UnitOfWork, owner: OwnerId, asset_id: UUID
) -> repository.Asset:
    async with uow.owner_transaction(owner) as session:
        asset = await repository.find_asset(session, asset_id)
    if asset is None:
        raise NotFound()
    return asset


async def change_asset(
    uow: UnitOfWork, owner: OwnerId, asset_id: UUID, changes: schemas.AssetChanges
) -> repository.Asset:
    async with uow.owner_transaction(owner) as session:
        if changes.identifiers is not MISSING:
            await repository.lock_identifiers(session, owner)
        asset = await repository.find_asset(session, asset_id, for_update=True)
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
            await repository.rename_asset(session, asset_id, changed.name)
        if changed.identifiers != asset.identifiers:
            await repository.delete_identifiers(session, asset_id)
            await _register_identifiers(session, owner, changed)
    return changed


def _found(account: repository.Account | None) -> repository.Account:
    if account is None:
        raise NotFound()
    return account


def _on(account: repository.Account, day: date) -> repository.Account:
    return replace(
        account,
        status=status_on(account.closed_on, day),
        terms=terms_in_effect(account.terms_versions, day),
    )


def _deposit_terms(sent: schemas.DepositTermsRequest) -> DepositTerms:
    return DepositTerms(
        **sent.model_dump(exclude={"expected_payments"}),
        expected_payments=tuple(
            ExpectedPayment(**payment.model_dump())
            for payment in sent.expected_payments
        ),
    )


def _refuse_terms_of_another_kind(account: repository.Account) -> None:
    if not has_deposit_terms(account.kind):
        raise InvalidField("terms", NOT_A_TERM_DEPOSIT)


async def add_terms_version(
    session: AsyncSession,
    owner: OwnerId,
    account: repository.Account,
    terms: DepositTerms,
    source: ImportSource | None = None,
) -> UUID:
    """Store the version of the terms' date at the account, which the caller has
    locked, for manual entry and import commit alike, and return its ID.

    Expected payments are contract terms: stored with the version, never posted.
    """
    _refuse_terms_of_another_kind(account)
    refused = await _unknown_currencies(
        session,
        [
            (f"terms.expected_payments.{index}.currency", payment.currency)
            for index, payment in enumerate(terms.expected_payments)
        ],
    )
    if refused:
        raise InvalidFields(*refused)
    return await repository.put_deposit_terms(
        session,
        owner,
        account.id,
        terms,
        None if source is None else source.import_job_id,
    )


async def _unknown_currencies(
    session: AsyncSession, sent: Sequence[tuple[str, str]]
) -> list[tuple[str, str]]:
    known = await repository.known_currencies(session, {code for _, code in sent})
    return _refused(sent, known)


def _refused(
    sent: Iterable[tuple[str, str]], known: Collection[str]
) -> list[tuple[str, str]]:
    return [(path, UNKNOWN_CURRENCY) for path, code in sent if code not in known]


async def _ensure_fiat_assets(
    session: AsyncSession, owner: OwnerId, currencies: Sequence[str]
) -> None:
    assets = await repository.ensure_fiat_assets(session, owner, currencies)
    refused = _refused(
        ((f"currencies.{index}", code) for index, code in enumerate(currencies)),
        assets,
    )
    if refused:
        raise InvalidFields(*refused)


def _distinct(
    sent: Iterable[schemas.AssetIdentifier],
) -> tuple[repository.Identifier, ...]:
    return tuple(
        sorted(
            {repository.Identifier(**identifier.model_dump()) for identifier in sent}
        )
    )


async def _register_identifiers(
    session: AsyncSession, owner: OwnerId, asset: repository.Asset
) -> None:
    holder = await repository.insert_identifiers(
        session, owner, asset.id, asset.identifiers
    )
    if holder is not None:
        raise AssetIdentifierExists(holder)


def _refusal(error: IntegrityError) -> Exception | None:
    if sqlstate(error) not in {FOREIGN_KEY_VIOLATION, CHECK_VIOLATION}:
        return None
    match violated_constraint(error):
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

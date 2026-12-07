"""The owner's institutions, accounts with their deposit terms, assets and
settings (docs/api.md#catalog-and-settings).

Each use case runs in the caller's owner transaction, whose row policy hides
every other owner's rows. Another owner's record is therefore found nowhere,
and a reference to one breaks a composite foreign key: both are ``NotFound``,
as a record that doesn't exist is (docs/security.md#status-code-semantics).
"""

from collections.abc import AsyncGenerator, Collection, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date
from uuid import UUID

from pydantic import MISSING
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.catalog import repository, schemas
from src.catalog.core.accounts import (
    has_deposit_terms,
    may_record_institution,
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
    sqlstate,
    violated_constraint,
)
from src.db.uow import UnitOfWork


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
    async with _database_refusals(), uow.owner_transaction(owner) as session:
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
    async with _database_refusals(), uow.owner_transaction(owner) as session:
        institution = await repository.update_institution(
            session, institution_id, given
        )
    if institution is None:
        raise NotFound()
    return institution


async def list_accounts(
    uow: UnitOfWork, owner: OwnerId, filters: schemas.AccountFilters, today: date
) -> list[repository.Account]:
    """The accounts that match every filter, each shown for ``today``. The status
    filter compares the status today, and the maturity range the maturity of the
    deposit terms in effect today."""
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
    """Open the account, and show it for ``today``. Each of its currencies gets
    the owner's fiat asset, if the owner has none yet."""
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
    async with _database_refusals(), uow.owner_transaction(owner) as session:
        await _ensure_fiat_assets(session, owner, new.currencies)
        await repository.insert_account(session, owner, account)
    return _on(account, today)


async def get_account(
    uow: UnitOfWork, owner: OwnerId, account_id: UUID, on: date
) -> repository.Account:
    """The account, with its status and deposit terms on the day ``on``."""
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
    """Change the account's label, closing date or pension provider, or add a
    version of the deposit terms of a term deposit. Its ID stays the same, so its
    history stays with it. The account comes back shown for ``today``."""
    async with _database_refusals(), uow.owner_transaction(owner) as session:
        account = _found(
            await repository.find_account(session, account_id, for_update=True)
        )
        if changes.terms is not MISSING and not has_deposit_terms(account.kind):
            raise InvalidField("terms", NOT_A_TERM_DEPOSIT)
        # model_dump leaves out the fields the request left out.
        changed = replace(account, **changes.model_dump(exclude={"terms"}))
        if changed.institution_id is not None and not may_record_institution(
            account.kind, account.institution_id, changed.institution_id
        ):
            raise InvalidField("institution_id", INSTITUTION_CHANGE_FORBIDDEN)
        if changed != account:
            await repository.update_account(session, changed)
        if changes.terms is not MISSING:
            await _put_deposit_terms(session, owner, account_id, changes.terms)
            # Read back, so the terms come back as they are stored and as any
            # later read shows them.
            changed = _found(await repository.find_account(session, account_id))
    return _on(changed, today)


async def get_settings(uow: UnitOfWork, owner: OwnerId) -> OwnerSettings:
    async with uow.owner_transaction(owner) as session:
        return await repository.find_owner_settings(session, owner)


async def change_settings(
    uow: UnitOfWork, owner: OwnerId, changes: schemas.SettingsChanges
) -> OwnerSettings:
    """Change each setting sent, and only those. Each code sent that its
    reference list doesn't hold is refused, and then nothing changes."""
    # model_dump leaves out the settings the request left out.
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
    """Register a security or a cryptoasset. Its name is never compared with
    another asset's: only an identifier makes two records one asset."""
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
    """Rename the asset, or replace its identifiers. Its ID stays the same."""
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
    """``account`` as it is shown for ``day``: with its status that day and the
    deposit terms in effect then."""
    return replace(
        account,
        status=status_on(account.closed_on, day),
        terms=terms_in_effect(account.terms_versions, day),
    )


async def _put_deposit_terms(
    session: AsyncSession, owner: OwnerId, account_id: UUID, sent: schemas.DepositTerms
) -> None:
    """Store ``sent`` as the version of the account's terms of its date. Its
    expected payments are terms of the contract: they are stored with it, and
    post nothing."""
    terms = DepositTerms(
        **sent.model_dump(exclude={"expected_payments"}),
        expected_payments=tuple(
            ExpectedPayment(**payment.model_dump())
            for payment in sent.expected_payments
        ),
    )
    refused = await _unknown_currencies(
        session,
        [
            (f"terms.expected_payments.{index}.currency", payment.currency)
            for index, payment in enumerate(terms.expected_payments)
        ],
    )
    if refused:
        raise InvalidFields(*refused)
    await repository.put_deposit_terms(session, owner, account_id, terms)


async def _unknown_currencies(
    session: AsyncSession, sent: Sequence[tuple[str, str]]
) -> list[tuple[str, str]]:
    """The fields of ``sent`` whose currency the ISO 4217 list doesn't hold,
    as ``_refused`` gives them."""
    known = await repository.known_currencies(session, {code for _, code in sent})
    return _refused(sent, known)


def _refused(
    sent: Iterable[tuple[str, str]], known: Collection[str]
) -> list[tuple[str, str]]:
    """Each field of ``sent``, a path and a currency code, whose code isn't one
    of ``known``, with the reason that refuses it."""
    return [(path, UNKNOWN_CURRENCY) for path, code in sent if code not in known]


async def _ensure_fiat_assets(
    session: AsyncSession, owner: OwnerId, currencies: Sequence[str]
) -> None:
    """Make sure the owner has the fiat asset of each currency. A code that the
    ISO 4217 list doesn't hold is refused by its place in ``currencies``."""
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
    """The identifiers sent, each once, in the order an asset keeps them. They
    arrive in canonical form, so one identifier written two ways is the same one
    twice."""
    return tuple(
        sorted(
            {repository.Identifier(**identifier.model_dump()) for identifier in sent}
        )
    )


async def _register_identifiers(
    session: AsyncSession, owner: OwnerId, asset: repository.Asset
) -> None:
    """Give ``asset`` its identifiers, unless another asset has one of them."""
    holder = await repository.insert_identifiers(
        session, owner, asset.id, asset.identifiers
    )
    if holder is not None:
        raise AssetIdentifierExists(holder)


@asynccontextmanager
async def _database_refusals() -> AsyncGenerator[None]:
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

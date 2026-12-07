"""Queries on the catalog tables. Each one runs in the session owner's context,
whose row policy hides every other owner's rows."""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date
from itertools import groupby
from operator import attrgetter
from typing import Any
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    BindParameter,
    ColumnElement,
    Row,
    Select,
    String,
    Uuid,
    and_,
    any_,
    column,
    delete,
    exists,
    func,
    insert,
    literal,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncSession

from src.catalog.core.deposit_terms import DepositTerms, ExpectedPayment
from src.catalog.core.identifiers import SearchForms
from src.catalog.core.settings import OwnerSettings
from src.catalog.tables import (
    account_currencies,
    accounts,
    asset_identifiers,
    assets,
    deposit_expected_payments,
    deposit_terms,
    institutions,
    owner_settings,
    ref_countries,
    ref_currencies,
)
from src.common.ids import OwnerId, new_id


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
    alphabetical order. ``terms_versions`` are every version of its deposit
    terms, oldest first.

    ``status`` and ``terms`` are the account's status and the deposit terms in
    effect on the day it is shown for. The service sets them for that day, and
    they are ``None`` until it does.
    """

    id: UUID
    institution_id: UUID | None
    kind: str
    label: str
    tracking_mode: str
    custody_country: str | None
    opened_on: date | None
    closed_on: date | None
    currencies: tuple[str, ...]
    terms_versions: tuple[DepositTerms, ...] = ()
    status: str | None = None
    terms: DepositTerms | None = None


@dataclass(frozen=True, slots=True)
class SettingsChanges:
    """The settings to set. ``None`` keeps a setting as it is."""

    display_currency: str | None = None
    goal_currency: str | None = None
    spending_currency: str | None = None
    spending_country: str | None = None
    allow_cloud_processing: bool | None = None


@dataclass(frozen=True, slots=True, order=True)
class Identifier:
    """An identifier of an asset, in canonical form. A ticker has its
    ``exchange``, a contract its ``network``, and an ISIN neither.

    Identifiers sort by scheme, then value. Two of one scheme have the same
    fields set, so ``None`` is never compared with text.
    """

    scheme: str
    value: str
    exchange: str | None = None
    network: str | None = None


@dataclass(frozen=True, slots=True)
class Asset:
    """An asset of the owner's catalog. ``fiat_code`` is the ISO 4217 code of a
    fiat asset, and ``None`` for any other. ``identifiers`` are in order of
    scheme and value."""

    id: UUID
    asset_class: str
    name: str
    fiat_code: str | None
    identifiers: tuple[Identifier, ...]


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
# Each account once per expected payment of each version of its terms, with
# NULLs where it has no version or a version has no payment, oldest account
# first and each one's versions oldest first. One statement reads an account and
# its terms from one snapshot, so a change committed meanwhile is seen whole or
# not at all.
_ACCOUNTS = (
    select(
        accounts.c.id,
        accounts.c.institution_id,
        accounts.c.kind,
        accounts.c.label,
        accounts.c.tracking_mode,
        accounts.c.custody_country,
        accounts.c.opened_on,
        accounts.c.closed_on,
        _CURRENCIES.label("currencies"),
        deposit_terms.c.id.label("terms_id"),
        deposit_terms.c.effective_on,
        deposit_terms.c.maturity_on,
        deposit_terms.c.rate,
        deposit_terms.c.rate_unit,
        deposit_terms.c.compounding,
        deposit_terms.c.top_ups,
        deposit_terms.c.renewal,
        deposit_terms.c.early_withdrawal,
        deposit_terms.c.notes,
        deposit_expected_payments.c.due_on,
        deposit_expected_payments.c.amount,
        deposit_expected_payments.c.currency_code,
        deposit_expected_payments.c.kind.label("payment_kind"),
    )
    .select_from(
        accounts.outerjoin(
            deposit_terms,
            and_(
                deposit_terms.c.owner_id == accounts.c.owner_id,
                deposit_terms.c.account_id == accounts.c.id,
            ),
        ).outerjoin(
            deposit_expected_payments,
            and_(
                deposit_expected_payments.c.owner_id == deposit_terms.c.owner_id,
                deposit_expected_payments.c.terms_id == deposit_terms.c.id,
            ),
        )
    )
    .order_by(
        accounts.c.id,
        deposit_terms.c.effective_on,
        deposit_expected_payments.c.due_on,
        deposit_expected_payments.c.id,
    )
)
# Each asset once per identifier, or once with NULLs if it has none, oldest asset
# first. One statement reads an asset and its identifiers from one snapshot, so a
# change committed meanwhile is seen whole or not at all.
_ASSETS = (
    select(
        assets.c.id,
        assets.c.asset_class,
        assets.c.name,
        assets.c.fiat_code,
        asset_identifiers.c.scheme,
        asset_identifiers.c.value_normalized,
        asset_identifiers.c.exchange,
        asset_identifiers.c.network,
    )
    .select_from(
        assets.outerjoin(
            asset_identifiers,
            and_(
                asset_identifiers.c.owner_id == assets.c.owner_id,
                asset_identifiers.c.asset_id == assets.c.id,
            ),
        )
    )
    .order_by(assets.c.id)
)


async def insert_owner_settings(
    session: AsyncSession, owner: OwnerId, settings: OwnerSettings
) -> None:
    """Insert ``owner``'s settings row. The session must be in ``owner``'s context."""
    await session.execute(
        insert(owner_settings).values(
            owner_id=owner,
            display_currency=settings.display_currency,
            goal_currency=settings.goal_currency,
            spending_currency=settings.spending_currency,
            spending_country=settings.spending_country,
            allow_cloud_processing=settings.allow_cloud_processing,
        )
    )


async def find_owner_settings(session: AsyncSession, owner: OwnerId) -> OwnerSettings:
    """``owner``'s settings, which every user has from its first request."""
    row = (
        await session.execute(
            select(
                owner_settings.c.display_currency,
                owner_settings.c.goal_currency,
                owner_settings.c.spending_currency,
                owner_settings.c.spending_country,
                owner_settings.c.allow_cloud_processing,
            ).where(owner_settings.c.owner_id == owner)
        )
    ).one()
    return OwnerSettings(
        display_currency=row.display_currency,
        goal_currency=row.goal_currency,
        spending_currency=row.spending_currency,
        spending_country=row.spending_country,
        allow_cloud_processing=row.allow_cloud_processing,
    )


async def update_owner_settings(
    session: AsyncSession, owner: OwnerId, changes: SettingsChanges
) -> OwnerSettings:
    """Apply ``changes``, record when, and return ``owner``'s settings as they are
    now. One statement sets only the settings that change, so two changes of
    different settings at once both last.

    The time is the clock's when the row is written, not the start of the
    transaction, as ``now()`` would give: a transaction that starts first can
    write last, and its change is then the latest.
    """
    values = {
        column: value
        for column, value in (
            (owner_settings.c.display_currency, changes.display_currency),
            (owner_settings.c.goal_currency, changes.goal_currency),
            (owner_settings.c.spending_currency, changes.spending_currency),
            (owner_settings.c.spending_country, changes.spending_country),
            (owner_settings.c.allow_cloud_processing, changes.allow_cloud_processing),
        )
        if value is not None
    }
    if values:
        await session.execute(
            update(owner_settings)
            .where(owner_settings.c.owner_id == owner)
            .values({**values, owner_settings.c.updated_at: func.clock_timestamp()})
        )
    return await find_owner_settings(session, owner)


async def insert_institution(
    session: AsyncSession, owner: OwnerId, institution: Institution
) -> None:
    await session.execute(
        insert(institutions).values(
            owner_id=owner,
            id=institution.id,
            name=institution.name,
            type=institution.type,
            country_code=institution.country,
        )
    )


async def country_exists(session: AsyncSession, code: str) -> bool:
    """Whether ``code`` is in the ISO 3166-1 reference list."""
    return bool(
        await session.scalar(select(exists().where(ref_countries.c.code == code)))
    )


async def known_currencies(session: AsyncSession, codes: Collection[str]) -> set[str]:
    """Those of ``codes`` that the ISO 4217 reference list holds."""
    return set(
        await session.scalars(
            select(ref_currencies.c.code).where(
                ref_currencies.c.code == any_(_codes(codes))
            )
        )
    )


def _codes(codes: Collection[str]) -> BindParameter[Sequence[str]]:
    """``codes`` as one array parameter. A statement takes at most 65,535
    parameters, and an IN list would take one per code."""
    return literal(list(codes), ARRAY(String))


async def find_institution(
    session: AsyncSession, institution_id: UUID
) -> Institution | None:
    row = (
        await session.execute(_INSTITUTIONS.where(institutions.c.id == institution_id))
    ).one_or_none()
    return None if row is None else _institution(row)


async def list_institutions(
    session: AsyncSession, country: str | None, type_: str | None
) -> list[Institution]:
    """The institutions in ``country`` and of ``type_``, either one ``None`` for
    any, oldest first."""
    query = _INSTITUTIONS.order_by(institutions.c.id)
    if country is not None:
        query = query.where(institutions.c.country_code == country)
    if type_ is not None:
        query = query.where(institutions.c.type == type_)
    return [_institution(row) for row in await session.execute(query)]


async def update_institution(
    session: AsyncSession, institution_id: UUID, changes: InstitutionChanges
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
        await session.execute(
            update(institutions)
            .where(institutions.c.id == institution_id)
            .values(values)
        )
    return await find_institution(session, institution_id)


async def insert_account(
    session: AsyncSession, owner: OwnerId, account: Account
) -> None:
    await session.execute(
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
        await session.execute(
            insert(account_currencies),
            [
                {
                    "owner_id": owner,
                    "id": new_id(),
                    "account_id": account.id,
                    "currency_code": code,
                }
                for code in account.currencies
            ],
        )


async def find_account(
    session: AsyncSession, account_id: UUID, *, for_update: bool = False
) -> Account | None:
    """The account, or ``None`` if the owner has no such account. ``for_update``
    locks it until the transaction ends, so a change decided from it can't race
    another."""
    if for_update:
        # Locked first, then read: each statement sees what was committed when
        # it starts. One statement that read and locked at once would see the
        # terms as they were before it waited for the lock.
        await session.execute(
            select(accounts.c.id).where(accounts.c.id == account_id).with_for_update()
        )
    found = await _accounts(session, _ACCOUNTS.where(accounts.c.id == account_id))
    return found[0] if found else None


async def list_accounts(
    session: AsyncSession, institution_id: UUID | None, kind: str | None
) -> list[Account]:
    """The accounts at ``institution_id`` and of ``kind``, each one ``None`` for
    any, oldest first."""
    query = _ACCOUNTS
    if institution_id is not None:
        query = query.where(accounts.c.institution_id == institution_id)
    if kind is not None:
        query = query.where(accounts.c.kind == kind)
    return await _accounts(session, query)


async def update_account(session: AsyncSession, account: Account) -> None:
    """Store the label, closing date and institution of ``account``, the only
    fields that change once it is open."""
    await session.execute(
        update(accounts)
        .where(accounts.c.id == account.id)
        .values(
            label=account.label,
            closed_on=account.closed_on,
            institution_id=account.institution_id,
        )
    )


async def put_deposit_terms(
    session: AsyncSession, owner: OwnerId, account_id: UUID, terms: DepositTerms
) -> None:
    """Make ``terms`` the version of the account's deposit terms that takes
    effect on ``terms.effective_on``, with its expected payments. A version of
    that date is replaced in place, with its payments, so sending the same terms
    again changes nothing."""
    stated = {
        "maturity_on": terms.maturity_on,
        "rate": terms.rate,
        "rate_unit": terms.rate_unit,
        "compounding": terms.compounding,
        "top_ups": terms.top_ups,
        "renewal": terms.renewal,
        "early_withdrawal": terms.early_withdrawal,
        "notes": terms.notes,
    }
    statement = upsert(deposit_terms).values(
        owner_id=owner,
        id=new_id(),
        account_id=account_id,
        effective_on=terms.effective_on,
        **stated,
    )
    terms_id = (
        await session.scalars(
            statement.on_conflict_do_update(
                index_elements=[
                    deposit_terms.c.owner_id,
                    deposit_terms.c.account_id,
                    deposit_terms.c.effective_on,
                ],
                set_={name: statement.excluded[name] for name in stated},
            ).returning(deposit_terms.c.id)
        )
    ).one()
    await session.execute(
        delete(deposit_expected_payments).where(
            deposit_expected_payments.c.terms_id == terms_id
        )
    )
    if terms.expected_payments:
        await session.execute(
            insert(deposit_expected_payments),
            [
                {
                    "owner_id": owner,
                    "id": new_id(),
                    "terms_id": terms_id,
                    "due_on": payment.due_on,
                    "amount": payment.amount,
                    "currency_code": payment.currency,
                    "kind": payment.kind,
                }
                for payment in terms.expected_payments
            ],
        )


async def ensure_fiat_assets(
    session: AsyncSession, owner: OwnerId, currencies: Collection[str]
) -> dict[str, UUID]:
    """The IDs of ``owner``'s fiat assets of ``currencies``, by code, each one
    created with the currency's ISO name if the owner has none yet. A code that
    the ISO 4217 reference list doesn't hold is left out. The session must be in
    ``owner``'s context.

    Two transactions that create the same one at once meet at the unique index on
    ``(owner_id, fiat_code)``: the second waits for the first and inserts nothing
    once it commits, and the select that follows finds the first one's asset. The
    insert takes the codes in order, so two that create the same two never wait
    for each other the other way round.
    """
    if not currencies:
        return {}
    codes = sorted(set(currencies))
    # Each code once, with an ID for its asset, as two arrays: two parameters
    # however many codes there are.
    sent = (
        func.unnest(literal([new_id() for _ in codes], ARRAY(Uuid)), _codes(codes))
        .table_valued(column("id", Uuid), column("code", String))
        .render_derived(name="sent")
    )
    await session.execute(
        upsert(assets)
        .from_select(
            ["owner_id", "id", "asset_class", "name", "fiat_code"],
            select(
                literal(owner),
                sent.c.id,
                literal("fiat"),
                ref_currencies.c.name,
                ref_currencies.c.code,
            )
            .join_from(sent, ref_currencies, ref_currencies.c.code == sent.c.code)
            .order_by(ref_currencies.c.code),
        )
        .on_conflict_do_nothing(
            index_elements=[assets.c.owner_id, assets.c.fiat_code],
            index_where=assets.c.fiat_code.is_not(None),
        )
    )
    found = await session.execute(
        select(assets.c.fiat_code, assets.c.id).where(
            assets.c.fiat_code == any_(_codes(codes))
        )
    )
    return {code: asset_id for code, asset_id in found}


async def insert_asset(session: AsyncSession, owner: OwnerId, asset: Asset) -> None:
    """Insert ``asset`` without its identifiers, which ``insert_identifiers``
    adds."""
    await session.execute(
        insert(assets).values(
            owner_id=owner,
            id=asset.id,
            asset_class=asset.asset_class,
            name=asset.name,
            fiat_code=asset.fiat_code,
        )
    )


async def lock_identifiers(session: AsyncSession, owner: OwnerId) -> None:
    """Wait until no other transaction writes ``owner``'s asset identifiers, and
    make every later one wait until this transaction ends.

    The writes of one owner's identifiers then run one at a time. Two at once
    could each wait for a row the other holds, when one frees an identifier and
    takes another's while the other does the reverse, and PostgreSQL would end
    one of them as a deadlock. Take the lock before any other of the
    transaction's locks, so every writer takes them in the same order.
    """
    key = func.hashtextextended(f"portled.asset_identifiers {owner}", 0)
    await session.execute(select(func.pg_advisory_xact_lock(key)))


async def insert_identifiers(
    session: AsyncSession,
    owner: OwnerId,
    asset_id: UUID,
    identifiers: Sequence[Identifier],
) -> UUID | None:
    """Give ``asset_id`` these distinct ``identifiers``. Returns ``None``, or the
    ID of another asset that has one of them already, in which case the caller
    must roll the transaction back. The caller holds ``lock_identifiers``.

    A conflicting row is updated to the value it has, which changes nothing but
    returns its asset in the same statement that found it.
    """
    if not identifiers:
        return None
    statement = upsert(asset_identifiers).values(
        [
            {
                "owner_id": owner,
                "id": new_id(),
                "asset_id": asset_id,
                "scheme": identifier.scheme,
                "value_normalized": identifier.value,
                "exchange": identifier.exchange,
                "network": identifier.network,
            }
            for identifier in identifiers
        ]
    )
    holders = await session.scalars(
        statement.on_conflict_do_update(
            index_elements=[
                asset_identifiers.c.owner_id,
                asset_identifiers.c.scheme,
                asset_identifiers.c.value_normalized,
                asset_identifiers.c.exchange,
                asset_identifiers.c.network,
            ],
            set_={"asset_id": asset_identifiers.c.asset_id},
        ).returning(asset_identifiers.c.asset_id)
    )
    return next((holder for holder in holders if holder != asset_id), None)


async def find_asset(
    session: AsyncSession, asset_id: UUID, *, for_update: bool = False
) -> Asset | None:
    """The asset, or ``None`` if the owner has no such asset. ``for_update`` locks
    it until the transaction ends, so two changes to it can't interleave."""
    if for_update:
        # Locked first, then read: each statement sees what was committed when
        # it starts, so the read sees the change of a transaction that held the
        # lock before this one.
        await session.execute(
            select(assets.c.id).where(assets.c.id == asset_id).with_for_update()
        )
    found = await _assets(session, _ASSETS.where(assets.c.id == asset_id))
    return found[0] if found else None


async def list_assets(
    session: AsyncSession,
    asset_class: str | None,
    name_part: str | None,
    identifier: SearchForms | None,
) -> list[Asset]:
    """The assets of ``asset_class``, whose name contains ``name_part`` in any
    case, and that have ``identifier`` as an identifier or a currency code, each
    one ``None`` for any, oldest first. Each kind of identifier is compared in its
    own form."""
    query = _ASSETS
    if asset_class is not None:
        query = query.where(assets.c.asset_class == asset_class)
    if name_part is not None:
        query = query.where(assets.c.name.icontains(name_part, autoescape=True))
    if identifier is not None:
        query = query.where(_identified_by(identifier))
    return await _assets(session, query)


def _identified_by(identifier: SearchForms) -> ColumnElement[bool]:
    """The condition that an asset has ``identifier``, in the form of the scheme
    of one of its identifiers, or as its currency code."""
    forms = {"ticker": identifier.ticker, "contract": identifier.contract_address}
    if identifier.isin is not None:
        forms["isin"] = identifier.isin
    identified = select(asset_identifiers.c.asset_id).where(
        or_(
            *(
                and_(
                    asset_identifiers.c.scheme == scheme,
                    asset_identifiers.c.value_normalized == form,
                )
                for scheme, form in forms.items()
            )
        )
    )
    if identifier.currency is None:
        return assets.c.id.in_(identified)
    return or_(assets.c.id.in_(identified), assets.c.fiat_code == identifier.currency)


async def rename_asset(session: AsyncSession, asset_id: UUID, name: str) -> None:
    await session.execute(
        update(assets).where(assets.c.id == asset_id).values(name=name)
    )


async def delete_identifiers(session: AsyncSession, asset_id: UUID) -> None:
    """Remove every identifier of ``asset_id``."""
    await session.execute(
        delete(asset_identifiers).where(asset_identifiers.c.asset_id == asset_id)
    )


async def _assets(
    session: AsyncSession, query: Select[*tuple[Any, ...]]
) -> list[Asset]:
    """The assets that ``query``, ``_ASSETS`` with conditions, selects. Its rows
    are in order of asset, so the rows of one asset are next to each other."""
    rows = await session.execute(query)
    return [_asset(list(group)) for _, group in groupby(rows, key=attrgetter("id"))]


# The columns of a Core table are untyped, so a row's values are Any.
def _institution(row: Row[*tuple[Any, ...]]) -> Institution:
    return Institution(
        id=row.id, name=row.name, type=row.type, country=row.country_code
    )


async def _accounts(
    session: AsyncSession, query: Select[*tuple[Any, ...]]
) -> list[Account]:
    """The accounts that ``query``, ``_ACCOUNTS`` with conditions, selects. Its
    rows are in order of account, then of version, so the rows of one account,
    and of one of its versions, are next to each other."""
    rows = await session.execute(query)
    return [_account(list(group)) for _, group in groupby(rows, key=attrgetter("id"))]


def _account(rows: Sequence[Row[*tuple[Any, ...]]]) -> Account:
    """An account from its rows of ``_ACCOUNTS``."""
    first = rows[0]
    versions = groupby(rows, key=attrgetter("terms_id"))
    return Account(
        id=first.id,
        institution_id=first.institution_id,
        kind=first.kind,
        label=first.label,
        tracking_mode=first.tracking_mode,
        custody_country=first.custody_country,
        opened_on=first.opened_on,
        closed_on=first.closed_on,
        currencies=tuple(sorted(first.currencies or ())),
        terms_versions=tuple(
            _deposit_terms(list(version))
            for terms_id, version in versions
            if terms_id is not None
        ),
    )


def _deposit_terms(rows: Sequence[Row[*tuple[Any, ...]]]) -> DepositTerms:
    """A version of deposit terms from its rows of ``_ACCOUNTS``: one per
    expected payment, or one without a payment. A payment always has a due
    date."""
    first = rows[0]
    return DepositTerms(
        effective_on=first.effective_on,
        rate=first.rate,
        rate_unit=first.rate_unit,
        maturity_on=first.maturity_on,
        compounding=first.compounding,
        top_ups=first.top_ups,
        renewal=first.renewal,
        early_withdrawal=first.early_withdrawal,
        notes=first.notes,
        expected_payments=tuple(
            ExpectedPayment(
                due_on=row.due_on,
                amount=row.amount,
                currency=row.currency_code,
                kind=row.payment_kind,
            )
            for row in rows
            if row.due_on is not None
        ),
    )


def _asset(rows: Sequence[Row[*tuple[Any, ...]]]) -> Asset:
    """An asset from its rows of ``_ASSETS``: one per identifier, or one without
    an identifier."""
    first = rows[0]
    return Asset(
        id=first.id,
        asset_class=first.asset_class,
        name=first.name,
        fiat_code=first.fiat_code,
        identifiers=tuple(
            sorted(_identifier(row) for row in rows if row.scheme is not None)
        ),
    )


def _identifier(row: Row[*tuple[Any, ...]]) -> Identifier:
    return Identifier(
        scheme=row.scheme,
        value=row.value_normalized,
        exchange=row.exchange,
        network=row.network,
    )

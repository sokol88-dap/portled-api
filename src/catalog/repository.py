"""Queries on the catalog tables, in the session owner's context."""

from collections import defaultdict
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
    id: UUID
    name: str
    type: str
    country: str


@dataclass(frozen=True, slots=True)
class InstitutionChanges:
    """``None`` keeps a field as it is."""

    name: str | None = None
    type: str | None = None
    country: str | None = None


@dataclass(frozen=True, slots=True)
class Account:
    """``status`` and ``terms`` are ``None`` until the service sets them for a day."""

    id: UUID
    institution_id: UUID | None
    kind: str
    label: str
    tracking_mode: str
    custody_country: str | None
    opened_on: date | None
    closed_on: date | None
    allow_negative: bool
    currencies: tuple[str, ...]
    terms_versions: tuple[DepositTerms, ...] = ()
    status: str | None = None
    terms: DepositTerms | None = None


@dataclass(frozen=True, slots=True)
class Currency:
    """An ISO 4217 currency. ``minor_units`` is None where the list says N.A., as
    for gold."""

    code: str
    name: str
    minor_units: int | None


@dataclass(frozen=True, slots=True)
class Country:
    """An ISO 3166-1 country, by its alpha-2 code."""

    code: str
    name: str


@dataclass(frozen=True, slots=True)
class SettingsChanges:
    """``None`` keeps a setting as it is."""

    display_currency: str | None = None
    goal_currency: str | None = None
    spending_currency: str | None = None
    spending_country: str | None = None
    allow_cloud_processing: bool | None = None


@dataclass(frozen=True, slots=True, order=True)
class Identifier:
    """Sorts by scheme, then value. One scheme always sets the same fields, so
    ``None`` is never compared with text."""

    scheme: str
    value: str
    exchange: str | None = None
    network: str | None = None


@dataclass(frozen=True, slots=True)
class Asset:
    id: UUID
    asset_class: str
    name: str
    fiat_code: str | None
    identifiers: tuple[Identifier, ...]


_ISO_CURRENCIES = select(
    ref_currencies.c.code, ref_currencies.c.name, ref_currencies.c.minor_units
)
# ISO 4217 codes that name no currency: one is for testing, and the other says
# that no currency is involved.
_NOT_A_CURRENCY = ("XTS", "XXX")

_INSTITUTIONS = select(
    institutions.c.id,
    institutions.c.name,
    institutions.c.type,
    institutions.c.country_code,
)

_CURRENCIES = (
    select(func.array_agg(account_currencies.c.currency_code))
    .where(account_currencies.c.account_id == accounts.c.id)
    .scalar_subquery()
)
# One row per expected payment of each terms version, all from one snapshot.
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
        accounts.c.allow_negative,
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
    """Run in ``owner``'s own context."""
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


async def lock_cloud_consent(session: AsyncSession, owner: OwnerId) -> bool:
    """The owner's ``allow_cloud_processing``, share-locked until the transaction
    ends: a change waits until what is decided on it has committed."""
    allowed: bool = (
        await session.execute(
            select(owner_settings.c.allow_cloud_processing)
            .where(owner_settings.c.owner_id == owner)
            .with_for_update(read=True)
        )
    ).scalar_one()
    return allowed


async def update_owner_settings(
    session: AsyncSession, owner: OwnerId, changes: SettingsChanges
) -> OwnerSettings:
    """Set only changed columns, so concurrent changes of different settings last.

    ``clock_timestamp()``, not ``now()``: a transaction that starts first can
    write last.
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
    return bool(
        await session.scalar(select(exists().where(ref_countries.c.code == code)))
    )


async def known_currencies(session: AsyncSession, codes: Collection[str]) -> set[str]:
    return set(
        await session.scalars(
            select(ref_currencies.c.code).where(
                ref_currencies.c.code == any_(_codes(codes))
            )
        )
    )


async def find_currency(session: AsyncSession, code: str) -> Currency | None:
    row = (
        await session.execute(_ISO_CURRENCIES.where(ref_currencies.c.code == code))
    ).one_or_none()
    return None if row is None else Currency(row.code, row.name, row.minor_units)


async def list_currencies(session: AsyncSession) -> list[Currency]:
    """Every currency by code, without the codes that name none."""
    rows = await session.execute(
        _ISO_CURRENCIES.where(ref_currencies.c.code.not_in(_NOT_A_CURRENCY)).order_by(
            ref_currencies.c.code
        )
    )
    return [Currency(row.code, row.name, row.minor_units) for row in rows]


async def list_countries(session: AsyncSession) -> list[Country]:
    rows = await session.execute(
        select(ref_countries.c.code, ref_countries.c.name).order_by(
            ref_countries.c.code
        )
    )
    return [Country(row.code, row.name) for row in rows]


def _codes(codes: Collection[str]) -> BindParameter[Sequence[str]]:
    """One array parameter: an IN list takes one per code, of at most 65,535."""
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
    query = _INSTITUTIONS.order_by(institutions.c.id)
    if country is not None:
        query = query.where(institutions.c.country_code == country)
    if type_ is not None:
        query = query.where(institutions.c.type == type_)
    return [_institution(row) for row in await session.execute(query)]


async def update_institution(
    session: AsyncSession, institution_id: UUID, changes: InstitutionChanges
) -> Institution | None:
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
            allow_negative=account.allow_negative,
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
    if for_update:
        # Lock, then read: one locking read would see the terms from before its wait.
        await session.execute(
            select(accounts.c.id).where(accounts.c.id == account_id).with_for_update()
        )
    found = await _accounts(session, _ACCOUNTS.where(accounts.c.id == account_id))
    return found[0] if found else None


async def find_accounts(
    session: AsyncSession, account_ids: Collection[UUID]
) -> dict[UUID, Account]:
    """Those of ``account_ids`` the session's owner has, with every terms version."""
    found = await _accounts(session, _ACCOUNTS.where(accounts.c.id.in_(account_ids)))
    return {account.id: account for account in found}


async def snapshot_mode_currencies(
    session: AsyncSession, *, account_id: UUID | None, asset_id: UUID | None
) -> set[tuple[UUID, UUID]]:
    """Each snapshot-mode account's declared currencies, as (account, fiat asset)
    pairs: what it holds, observed yet or not. A filter left out matches every
    account or asset."""
    query = (
        select(account_currencies.c.account_id, assets.c.id)
        .join_from(
            account_currencies,
            accounts,
            accounts.c.id == account_currencies.c.account_id,
        )
        .join_from(
            account_currencies,
            assets,
            assets.c.fiat_code == account_currencies.c.currency_code,
        )
        .where(accounts.c.tracking_mode == "snapshot")
    )
    if account_id is not None:
        query = query.where(account_currencies.c.account_id == account_id)
    if asset_id is not None:
        query = query.where(assets.c.id == asset_id)
    return {(row.account_id, row.id) for row in await session.execute(query)}


async def list_accounts(
    session: AsyncSession, institution_id: UUID | None, kind: str | None
) -> list[Account]:
    query = _ACCOUNTS
    if institution_id is not None:
        query = query.where(accounts.c.institution_id == institution_id)
    if kind is not None:
        query = query.where(accounts.c.kind == kind)
    return await _accounts(session, query)


async def update_account(session: AsyncSession, account: Account) -> None:
    """Only the label, the dates and the institution change once an account is open."""
    await session.execute(
        update(accounts)
        .where(accounts.c.id == account.id)
        .values(
            label=account.label,
            opened_on=account.opened_on,
            closed_on=account.closed_on,
            institution_id=account.institution_id,
        )
    )


async def put_deposit_terms(
    session: AsyncSession,
    owner: OwnerId,
    account_id: UUID,
    terms: DepositTerms,
    import_job_id: UUID | None = None,
) -> UUID:
    """Replace the version of that date and its payments, and return the version's
    ID, which stays. It then comes from the import, or from its owner without one,
    whatever it came from before."""
    stated = {
        "source_kind": "manual" if import_job_id is None else "import",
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
    terms_id: UUID = (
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
                    "source": (
                        "manual" if import_job_id is None else str(import_job_id)
                    ),
                }
                for payment in terms.expected_payments
            ],
        )
    return terms_id


async def fiat_asset_ids(
    session: AsyncSession, currencies: Collection[str]
) -> dict[str, UUID]:
    """The owner's fiat assets of ``currencies``, by code."""
    found = await session.execute(
        select(assets.c.fiat_code, assets.c.id).where(
            assets.c.fiat_code == any_(_codes(currencies))
        )
    )
    return {code: asset_id for code, asset_id in found}


async def identified_assets(
    session: AsyncSession, values: Collection[str]
) -> dict[str, UUID]:
    """For each of ``values`` that an identifier of exactly one of the owner's
    assets has, character for character, that asset."""
    found = await session.execute(
        select(asset_identifiers.c.value_normalized, asset_identifiers.c.asset_id)
        .where(asset_identifiers.c.value_normalized == any_(_codes(values)))
        .distinct()
    )
    named: defaultdict[str, list[UUID]] = defaultdict(list)
    for value, asset_id in found:
        named[value].append(asset_id)
    return {value: ids[0] for value, ids in named.items() if len(ids) == 1}


async def terms_accounts(
    session: AsyncSession, terms_ids: Collection[UUID]
) -> dict[UUID, UUID]:
    """The account of each of ``terms_ids`` the owner has."""
    found = await session.execute(
        select(deposit_terms.c.id, deposit_terms.c.account_id).where(
            deposit_terms.c.id == any_(literal(list(terms_ids), ARRAY(Uuid)))
        )
    )
    return {terms_id: account_id for terms_id, account_id in found}


async def ensure_fiat_assets(
    session: AsyncSession, owner: OwnerId, currencies: Collection[str]
) -> dict[str, UUID]:
    """Create any missing fiat assets of known ``currencies``; return IDs by code.

    Concurrent creators meet at the unique ``(owner_id, fiat_code)`` index, and
    codes go in sorted order, so they never deadlock.
    """
    if not currencies:
        return {}
    codes = sorted(set(currencies))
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
    return await fiat_asset_ids(session, codes)


async def insert_asset(session: AsyncSession, owner: OwnerId, asset: Asset) -> None:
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
    """Serialize writes of ``owner``'s identifiers until the transaction ends.

    Two writers swapping identifiers would otherwise deadlock. Take this lock
    before any other, so every writer locks in the same order.
    """
    key = func.hashtextextended(f"portled.asset_identifiers {owner}", 0)
    await session.execute(select(func.pg_advisory_xact_lock(key)))


async def insert_identifiers(
    session: AsyncSession,
    owner: OwnerId,
    asset_id: UUID,
    identifiers: Sequence[Identifier],
) -> UUID | None:
    """Return another asset already holding one of ``identifiers``, if any.

    The caller holds ``lock_identifiers`` and rolls back on a conflict. A
    conflicting row is "updated" to itself, so the same statement returns its asset.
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
    if for_update:
        # Lock, then read, so the read sees the previous lock holder's change.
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
    query = _ASSETS
    if asset_class is not None:
        query = query.where(assets.c.asset_class == asset_class)
    if name_part is not None:
        query = query.where(assets.c.name.icontains(name_part, autoescape=True))
    if identifier is not None:
        query = query.where(_identified_by(identifier))
    return await _assets(session, query)


def _identified_by(identifier: SearchForms) -> ColumnElement[bool]:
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
    await session.execute(
        delete(asset_identifiers).where(asset_identifiers.c.asset_id == asset_id)
    )


async def _assets(
    session: AsyncSession, query: Select[*tuple[Any, ...]]
) -> list[Asset]:
    """``query`` keeps ``_ASSETS``'s order, so each asset's rows are adjacent."""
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
    """``query`` keeps ``_ACCOUNTS``'s order, so each account's rows are adjacent."""
    rows = await session.execute(query)
    return [_account(list(group)) for _, group in groupby(rows, key=attrgetter("id"))]


def _account(rows: Sequence[Row[*tuple[Any, ...]]]) -> Account:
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
        allow_negative=first.allow_negative,
        currencies=tuple(sorted(first.currencies or ())),
        terms_versions=tuple(
            _deposit_terms(list(version))
            for terms_id, version in versions
            if terms_id is not None
        ),
    )


def _deposit_terms(rows: Sequence[Row[*tuple[Any, ...]]]) -> DepositTerms:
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

"""Queries on the ledger tables, in the session owner's context."""

from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Date,
    Row,
    Select,
    case,
    func,
    insert,
    literal,
    select,
    tuple_,
)
from sqlalchemy.ext.asyncio import AsyncSession

from src.catalog.tables import accounts, assets
from src.common.ids import OwnerId, new_id
from src.ledger.core.invariants import DailyNet
from src.ledger.core.movements import Component, Movement
from src.ledger.tables import (
    lot_allocations,
    movements,
    operation_components,
    operation_revisions,
    operations,
)


@dataclass(frozen=True, slots=True)
class AccountHolder:
    account_id: UUID
    kind: Literal["account"] = "account"


@dataclass(frozen=True, slots=True)
class TransitHolder:
    """The transfer's own holder of the units it has sent and not yet delivered."""

    operation_id: UUID
    kind: Literal["transit"] = "transit"


@dataclass(frozen=True, slots=True)
class PostedLeg:
    leg_no: int
    holder: AccountHolder | TransitHolder
    asset_id: UUID
    bucket: str
    quantity: Decimal
    effective_on: date
    role: str
    components: tuple[Component, ...]


@dataclass(frozen=True, slots=True)
class Operation:
    """An operation as its current revision states it, with its legs in order."""

    id: UUID
    type: str
    status: str
    revision: int
    occurred_on: date
    movements: tuple[PostedLeg, ...]


@dataclass(frozen=True, slots=True)
class PostingAccount:
    """What a posting checks about an account it writes legs at."""

    opened_on: date | None
    tracking_mode: str
    allow_negative: bool


@dataclass(frozen=True, slots=True)
class AccountMovement:
    """A current leg at an account, with the day the account opened."""

    account_id: UUID
    asset_id: UUID
    opened_on: date | None
    effective_on: date
    quantity: Decimal


_OPERATIONS = select(
    operations.c.id,
    operations.c.type,
    operations.c.status,
    operations.c.current_revision,
    operations.c.occurred_on,
)
_LEGS = select(
    movements.c.id,
    movements.c.operation_id,
    movements.c.leg_no,
    movements.c.account_id,
    movements.c.asset_id,
    movements.c.bucket,
    movements.c.quantity,
    movements.c.effective_on,
    movements.c.role,
).where(movements.c.is_current)


async def insert_operation(
    session: AsyncSession,
    owner: OwnerId,
    *,
    operation_id: UUID,
    revision_id: UUID,
    operation_type: str,
    occurred_on: date,
    payload: dict[str, Any],
) -> None:
    """A new operation and its original revision, which states its facts."""
    await session.execute(
        insert(operations).values(
            owner_id=owner,
            id=operation_id,
            type=operation_type,
            current_revision=1,
            status="active",
            occurred_on=occurred_on,
        )
    )
    await session.execute(
        insert(operation_revisions).values(
            owner_id=owner,
            id=revision_id,
            operation_id=operation_id,
            revision=1,
            kind="original",
            type=operation_type,
            payload=payload,
        )
    )


async def insert_movements(
    session: AsyncSession,
    owner: OwnerId,
    operation_id: UUID,
    revision_id: UUID,
    legs: Sequence[Movement],
) -> None:
    """Each leg, numbered in order, and the components it nets, linked to it."""
    leg_ids = [new_id() for _ in legs]
    await session.execute(
        insert(movements),
        [
            {
                "owner_id": owner,
                "id": leg_id,
                "operation_id": operation_id,
                "revision_id": revision_id,
                "leg_no": leg_no,
                "holder_kind": "transit" if leg.holder == "transit" else "account",
                "account_id": None if leg.holder == "transit" else leg.holder,
                "asset_id": leg.asset_id,
                "bucket": leg.bucket,
                "quantity": leg.quantity,
                "effective_on": leg.effective_on,
                "role": leg.role,
                "is_current": True,
            }
            for leg_no, (leg_id, leg) in enumerate(zip(leg_ids, legs, strict=True), 1)
        ],
    )
    components = [
        {
            "owner_id": owner,
            "id": new_id(),
            "revision_id": revision_id,
            "component": component.kind,
            "amount": component.amount,
            "asset_id": component.asset_id,
            "account_id": component.account_id,
            "booked_movement_id": leg_id,
        }
        for leg_id, leg in zip(leg_ids, legs, strict=True)
        for component in leg.components
    ]
    if components:
        await session.execute(insert(operation_components), components)


async def posting_accounts(
    session: AsyncSession, account_ids: Collection[UUID]
) -> dict[UUID, PostingAccount]:
    """Each of ``account_ids`` the owner has. Another owner's account is invisible."""
    rows = await session.execute(
        select(
            accounts.c.id,
            accounts.c.opened_on,
            accounts.c.tracking_mode,
            accounts.c.allow_negative,
        ).where(accounts.c.id.in_(account_ids))
    )
    return {
        row.id: PostingAccount(row.opened_on, row.tracking_mode, row.allow_negative)
        for row in rows
    }


async def fiat_assets(session: AsyncSession, asset_ids: Collection[UUID]) -> set[UUID]:
    """Those of ``asset_ids`` that are fiat currencies."""
    found = await session.scalars(
        select(assets.c.id).where(
            assets.c.id.in_(asset_ids), assets.c.asset_class == "fiat"
        )
    )
    return set(found)


async def daily_nets(
    session: AsyncSession,
    account_id: UUID,
    asset_id: UUID,
    *,
    anchor_on: date | None,
    since: date,
) -> list[DailyNet]:
    """The holding's current legs, as each bucket's net per day from ``since`` on.

    The legs before ``since`` are folded into two days, which leaves every balance
    from ``since`` on as it was: those on or before the anchor's day into that day,
    because the anchor holds them, and the rest into the day before ``since``.
    """
    days: list[tuple[ColumnElement[bool], ColumnElement[date]]] = [
        (movements.c.effective_on >= since, movements.c.effective_on)
    ]
    if anchor_on is not None:
        days.append((movements.c.effective_on <= anchor_on, literal(anchor_on, Date)))
    # No leg is earlier than the calendar's first day, so then nothing folds into
    # the day before, which doesn't exist.
    day_before = since if since == date.min else since - timedelta(days=1)
    day = case(*days, else_=literal(day_before, Date))
    # Grouped outside, so the day's parameters are bound once.
    legs = (
        select(movements.c.bucket, day.label("day"), movements.c.quantity)
        .where(
            movements.c.is_current,
            movements.c.account_id == account_id,
            movements.c.asset_id == asset_id,
        )
        .subquery()
    )
    rows = await session.execute(
        select(legs.c.bucket, legs.c.day, func.sum(legs.c.quantity).label("quantity"))
        .group_by(legs.c.bucket, legs.c.day)
        .order_by(legs.c.bucket, legs.c.day)
    )
    return [DailyNet(row.bucket, row.day, row.quantity) for row in rows]


async def first_leg_on(session: AsyncSession, account_id: UUID) -> date | None:
    """The day of the account's earliest current leg, if it has one."""
    first: date | None = await session.scalar(
        select(func.min(movements.c.effective_on)).where(
            movements.c.is_current, movements.c.account_id == account_id
        )
    )
    return first


async def find_operation(session: AsyncSession, operation_id: UUID) -> Operation | None:
    found = await _operations(
        session, _OPERATIONS.where(operations.c.id == operation_id)
    )
    return found[0] if found else None


async def list_operations(
    session: AsyncSession,
    *,
    account_id: UUID | None,
    asset_id: UUID | None,
    lot_id: UUID | None,
    operation_type: str | None,
    from_date: date | None,
    to_date: date | None,
    after: tuple[date, UUID] | None,
    limit: int,
) -> list[Operation]:
    """Up to ``limit + 1`` operations after ``after``, in (occurred_on, id) order.

    An account, an asset and a lot match an operation through one current leg that
    meets all of them, so an account finds the transfers it sent and those it
    received.
    """
    query = _OPERATIONS
    matching_legs = select(movements.c.id).where(
        movements.c.is_current, movements.c.operation_id == operations.c.id
    )
    if account_id is not None:
        matching_legs = matching_legs.where(movements.c.account_id == account_id)
    if asset_id is not None:
        matching_legs = matching_legs.where(movements.c.asset_id == asset_id)
    if lot_id is not None:
        matching_legs = matching_legs.join(
            lot_allocations, lot_allocations.c.movement_id == movements.c.id
        ).where(lot_allocations.c.lot_id == lot_id)
    if any(sent is not None for sent in (account_id, asset_id, lot_id)):
        query = query.where(matching_legs.exists())
    if operation_type is not None:
        query = query.where(operations.c.type == operation_type)
    if from_date is not None:
        query = query.where(operations.c.occurred_on >= from_date)
    if to_date is not None:
        query = query.where(operations.c.occurred_on <= to_date)
    if after is not None:
        query = query.where(tuple_(operations.c.occurred_on, operations.c.id) > after)
    return await _operations(
        session,
        query.order_by(operations.c.occurred_on, operations.c.id).limit(limit + 1),
    )


async def account_movements(
    session: AsyncSession,
    *,
    account_id: UUID | None,
    asset_id: UUID | None,
    through: date,
) -> list[AccountMovement]:
    """Current legs at ledger-mode accounts up to the end of ``through``, by account
    and asset.

    A transit leg has no account, so the join leaves it out. A snapshot-mode
    balance comes from its observations, never from its legs
    (docs/accounting.md#snapshot-mode).
    """
    query = (
        select(
            movements.c.account_id,
            movements.c.asset_id,
            accounts.c.opened_on,
            movements.c.effective_on,
            movements.c.quantity,
        )
        .join_from(movements, accounts, movements.c.account_id == accounts.c.id)
        .where(
            movements.c.is_current,
            movements.c.effective_on <= through,
            accounts.c.tracking_mode == "ledger",
        )
        .order_by(movements.c.account_id, movements.c.asset_id, movements.c.id)
    )
    if account_id is not None:
        query = query.where(movements.c.account_id == account_id)
    if asset_id is not None:
        query = query.where(movements.c.asset_id == asset_id)
    rows = (await session.execute(query)).all()
    return [AccountMovement(*row) for row in rows]


async def _operations(
    session: AsyncSession, query: Select[*tuple[Any, ...]]
) -> list[Operation]:
    """The operations ``query`` selects, each with its current legs."""
    rows = (await session.execute(query)).all()
    if not rows:
        return []
    legs = (
        await session.execute(
            _LEGS.where(
                movements.c.operation_id.in_([row.id for row in rows])
            ).order_by(movements.c.operation_id, movements.c.leg_no)
        )
    ).all()
    components = await _components(session, [leg.id for leg in legs])
    legs_by_operation: defaultdict[UUID, list[PostedLeg]] = defaultdict(list)
    for leg in legs:
        legs_by_operation[leg.operation_id].append(
            _leg(leg, components.get(leg.id, ()))
        )
    return [
        Operation(
            id=row.id,
            type=row.type,
            status=row.status,
            revision=row.current_revision,
            occurred_on=row.occurred_on,
            movements=tuple(legs_by_operation[row.id]),
        )
        for row in rows
    ]


async def _components(
    session: AsyncSession, leg_ids: Sequence[UUID]
) -> dict[UUID, tuple[Component, ...]]:
    """The components each leg nets, in the order they were written."""
    rows = (
        await session.execute(
            select(
                operation_components.c.booked_movement_id,
                operation_components.c.component,
                operation_components.c.asset_id,
                operation_components.c.amount,
                operation_components.c.account_id,
            )
            .where(operation_components.c.booked_movement_id.in_(leg_ids))
            .order_by(operation_components.c.id)
        )
    ).all()
    netted: defaultdict[UUID, list[Component]] = defaultdict(list)
    for row in rows:
        netted[row.booked_movement_id].append(
            Component(row.component, row.asset_id, row.amount, row.account_id)
        )
    return {leg_id: tuple(parts) for leg_id, parts in netted.items()}


def _leg(row: Row[*tuple[Any, ...]], components: tuple[Component, ...]) -> PostedLeg:
    holder = (
        TransitHolder(row.operation_id)
        if row.account_id is None
        else AccountHolder(row.account_id)
    )
    return PostedLeg(
        leg_no=row.leg_no,
        holder=holder,
        asset_id=row.asset_id,
        bucket=row.bucket,
        quantity=row.quantity,
        effective_on=row.effective_on,
        role=row.role,
        components=components,
    )

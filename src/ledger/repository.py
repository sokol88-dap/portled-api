"""Queries on the ledger tables, in the session owner's context."""

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import groupby
from operator import attrgetter
from typing import Any, Literal
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy import (
    ARRAY,
    BindParameter,
    ColumnElement,
    Date,
    Row,
    Select,
    TableValuedAlias,
    Text,
    Uuid,
    and_,
    any_,
    case,
    column,
    func,
    insert,
    literal,
    or_,
    select,
    union,
    union_all,
    update,
)
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncSession

from src.catalog.tables import accounts, assets
from src.common.ids import OwnerId, new_id
from src.common.ordering import SortOrder
from src.db.base import Quantity
from src.db.ordering import ordered_after
from src.imports.tables import document_fragments, evidence_links, evidence_refs
from src.ledger.core.balances import Snapshot, StatedParts
from src.ledger.core.commands import (
    ImportSource,
    LotPortion,
    OperationType,
    RecordSnapshot,
    Transfer,
)
from src.ledger.core.corrections import RevisionKind
from src.ledger.core.invariants import DailyNet
from src.ledger.core.links import RelatedComponent
from src.ledger.core.lots import HeldLeg, HeldThrough, measures_holdings
from src.ledger.core.movements import (
    BETWEEN_BUCKETS,
    Bucket,
    Component,
    LotAllocation,
    LotBasis,
    LotStatus,
    Movement,
)
from src.ledger.core.posting import OpenedLot, named_lot
from src.ledger.core.records import (
    PendingTransfer,
    RecordedLeg,
    RecordedSnapshot,
    SearchedQuantity,
    SourceRef,
)
from src.ledger.tables import (
    balance_snapshots,
    lot_allocations,
    lots,
    movements,
    operation_components,
    operation_links,
    operation_revisions,
    operation_sources,
    operations,
)

# How a charge booked on its own relates to its operation: so far the only way.
BOOKED_SEPARATELY = "booked_separately"
_TRANSFER: TypeAdapter[Transfer] = TypeAdapter(Transfer)


@dataclass(frozen=True, slots=True)
class AccountHolder:
    account_id: UUID
    kind: Literal["account"] = "account"


@dataclass(frozen=True, slots=True)
class TransitHolder:
    """The transfer's own holder of the units it has sent and not yet delivered."""

    operation_id: UUID
    kind: Literal["transit"] = "transit"


type StoredHolder = AccountHolder | TransitHolder


@dataclass(frozen=True, slots=True)
class TransitTransfer:
    """A transfer's transit holder, with the accounts it moves units between and the
    day it sent them."""

    operation_id: UUID
    from_account_id: UUID
    to_account_id: UUID
    sent_on: date
    kind: Literal["transit"] = "transit"


@dataclass(frozen=True, slots=True)
class TransitHolding:
    """Units of one asset a transfer has sent and not yet delivered."""

    holder: TransitTransfer
    asset_id: UUID
    quantity: Decimal


@dataclass(frozen=True, slots=True)
class LegLot:
    """A portion of a lot that a leg carries, signed like the leg."""

    lot_id: UUID
    quantity: Decimal
    basis: LotBasis


@dataclass(frozen=True, slots=True)
class PostedLeg:
    leg_no: int
    holder: StoredHolder
    asset_id: UUID
    bucket: str
    quantity: Decimal
    effective_on: date
    role: str
    components: tuple[Component, ...]
    lots: tuple[LegLot, ...]
    lot_status: LotStatus | None


@dataclass(frozen=True, slots=True)
class Lot:
    """A lot a buy opened. It is never split (ADR-0007)."""

    id: UUID
    origin_operation_id: UUID
    acquired_on: date
    original_quantity: Decimal
    cost_amount: Decimal | None
    cost_currency: str | None
    fee_amount: Decimal | None
    cost_status: str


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
class Revision:
    """One version of an operation's facts, as it was recorded. It never changes.
    ``cash_currency`` is the currency of a sell's cash, which its payload names only
    by asset."""

    revision: int
    kind: RevisionKind
    type: OperationType
    reason: str | None
    recorded_at: datetime
    payload: dict[str, object]
    cash_currency: str | None


@dataclass(frozen=True, slots=True)
class OperationDetail(Operation):
    """An operation as its current revision states it, and every revision it has
    had, in order."""

    revisions: tuple[Revision, ...]


@dataclass(frozen=True, slots=True)
class NewRevision:
    """A revision about to be written. A correction gives its ``reason``."""

    id: UUID
    revision: int
    kind: RevisionKind
    type: OperationType
    payload: dict[str, Any]
    reason: str | None = None
    source: ImportSource | None = None


@dataclass(frozen=True, slots=True)
class PostingAccount:
    """What a posting checks about an account it writes legs at."""

    opened_on: date | None
    closed_on: date | None
    tracking_mode: str
    allow_negative: bool


@dataclass(frozen=True, slots=True)
class AccountMovement:
    """A current leg at an account."""

    account_id: UUID
    asset_id: UUID
    bucket: Bucket
    effective_on: date
    quantity: Decimal


@dataclass(frozen=True, slots=True)
class StoredSnapshot:
    """A balance snapshot as recorded: the observation the core reads, and what its
    source states besides."""

    snapshot: Snapshot
    account_id: UUID
    asset_id: UUID
    available: Decimal | None
    blocked: Decimal | None
    restricted: Decimal | None
    in_transit: Decimal | None
    document_date: date | None
    source: str
    reason: str | None
    # The import that recorded it, if one did.
    import_job_id: UUID | None

    @property
    def stated(self) -> StatedParts:
        """The breakdown its source gives, each part None when it gives none."""
        return StatedParts(
            self.available, self.blocked, self.restricted, self.in_transit
        )


@dataclass(frozen=True, slots=True)
class Evidence:
    """A piece of an imported document that supports a record: the fields it states,
    its excerpt, and its place in the document."""

    import_id: UUID
    fields: list[str]
    excerpt: str
    locator: str
    page: int | None
    bbox: dict[str, str] | None
    sheet: str | None
    cell_range: str | None
    row_start: int | None
    row_end: int | None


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
    movements.c.lot_status,
).where(movements.c.is_current)
# Of the operation in the enclosing query: the last revision that isn't a void.
_LAST_STATED_REVISION = (
    select(operation_revisions.c.id)
    .where(
        operation_revisions.c.operation_id == operations.c.id,
        operation_revisions.c.kind != "void",
    )
    .order_by(operation_revisions.c.revision.desc())
    .limit(1)
    .correlate(operations)
    .scalar_subquery()
)


async def insert_operation(
    session: AsyncSession,
    owner: OwnerId,
    operation_id: UUID,
    original: NewRevision,
    *,
    occurred_on: date,
) -> None:
    """A new operation and its original revision, which states its facts."""
    await session.execute(
        insert(operations).values(
            owner_id=owner,
            id=operation_id,
            type=original.type,
            current_revision=original.revision,
            status="active",
            occurred_on=occurred_on,
        )
    )
    await insert_revision(session, owner, operation_id, original)


async def insert_revision(
    session: AsyncSession, owner: OwnerId, operation_id: UUID, revision: NewRevision
) -> None:
    await session.execute(
        insert(operation_revisions).values(
            owner_id=owner,
            id=revision.id,
            operation_id=operation_id,
            revision=revision.revision,
            kind=revision.kind,
            type=revision.type,
            payload=revision.payload,
            reason=revision.reason,
            document_date=(
                None if revision.source is None else revision.source.document_date
            ),
            **_recorded_from(
                None if revision.source is None else revision.source.import_job_id
            ),
        )
    )


def _recorded_from(import_job_id: UUID | None) -> dict[str, object]:
    """Where a record says it comes from: an import, or its owner."""
    return {
        "source_kind": "manual" if import_job_id is None else "import",
        "import_job_id": import_job_id,
    }


async def advance_operation(
    session: AsyncSession,
    operation_id: UUID,
    revision: NewRevision,
    *,
    occurred_on: date | None,
) -> None:
    """Make ``revision`` the operation's current one. The row follows it: its type,
    its status and ``occurred_on``, the day of its earliest leg. A void has no leg
    and keeps the type it voids, so the operation keeps its place in history."""
    changes: dict[str, object] = {
        "current_revision": revision.revision,
        "type": revision.type,
        "status": "voided" if revision.kind == "void" else "active",
    }
    if occurred_on is not None:
        changes["occurred_on"] = occurred_on
    await session.execute(
        update(operations).where(operations.c.id == operation_id).values(changes)
    )


async def current_movements(
    session: AsyncSession, operation_id: UUID
) -> list[Movement]:
    """The operation's current legs in order, each with the lots it carries: the
    legs a correction replaces."""
    legs = (
        await session.execute(
            _LEGS.where(movements.c.operation_id == operation_id).order_by(
                movements.c.leg_no
            )
        )
    ).all()
    carried = await _leg_lots(session, [leg.id for leg in legs])
    return [
        Movement(
            "transit" if leg.account_id is None else leg.account_id,
            leg.asset_id,
            leg.quantity,
            leg.effective_on,
            leg.role,
            leg.bucket,
            lots=tuple(
                LotAllocation(lot.lot_id, lot.quantity, lot.basis)
                for lot in carried.get(leg.id, ())
            ),
            lot_status=leg.lot_status,
        )
        for leg in legs
    ]


async def retire_movements(session: AsyncSession, operation_id: UUID) -> None:
    """Make the operation's current legs history: a correction replaces them."""
    await session.execute(
        update(movements)
        .where(movements.c.operation_id == operation_id, movements.c.is_current)
        .values(is_current=False)
    )


async def insert_movements(
    session: AsyncSession,
    owner: OwnerId,
    operation_id: UUID,
    revision_id: UUID,
    legs: Sequence[Movement],
) -> None:
    """Each leg, numbered in order, with its lot allocations and the components it
    nets. Every lot a leg carries is named, and written (``insert_lots``)."""
    leg_ids = [new_id() for _ in legs]
    allocations = [
        {
            "owner_id": owner,
            "id": new_id(),
            "movement_id": leg_id,
            "lot_id": named_lot(allocation.lot),
            "asset_id": leg.asset_id,
            "quantity": allocation.quantity,
            "basis": allocation.basis,
        }
        for leg_id, leg in zip(leg_ids, legs, strict=True)
        for allocation in leg.lots
    ]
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
                "lot_status": leg.lot_status,
            }
            for leg_no, (leg_id, leg) in enumerate(zip(leg_ids, legs, strict=True), 1)
        ],
    )
    if allocations:
        await session.execute(insert(lot_allocations), allocations)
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


async def has_asset(session: AsyncSession, asset_id: UUID) -> bool:
    """Whether the owner has the asset. Another owner's is invisible."""
    found = await session.scalar(select(assets.c.id).where(assets.c.id == asset_id))
    return found is not None


async def related_components(
    session: AsyncSession, related_operation_id: UUID, *, charge_id: UUID
) -> list[RelatedComponent]:
    """The components of the related operation's current revision, in the order
    they were written, each with whether a charge other than ``charge_id`` books it
    in that charge's current revision. Another owner's operation has none."""
    charges = operations.alias("charges")
    charge_revisions = operation_revisions.alias("charge_revisions")
    booked = (
        select(operation_links.c.id)
        .join(charge_revisions, charge_revisions.c.id == operation_links.c.revision_id)
        .join(
            charges,
            and_(
                charges.c.id == charge_revisions.c.operation_id,
                charges.c.current_revision == charge_revisions.c.revision,
            ),
        )
        .where(
            operation_links.c.component_id == operation_components.c.id,
            operation_links.c.operation_id != charge_id,
        )
        .exists()
    )
    rows = await session.execute(
        select(
            operation_components.c.id,
            operation_components.c.component,
            operation_components.c.asset_id,
            operation_components.c.amount,
            booked,
        )
        .join(
            operation_revisions,
            operation_revisions.c.id == operation_components.c.revision_id,
        )
        .join(
            operations,
            and_(
                operations.c.id == operation_revisions.c.operation_id,
                operations.c.current_revision == operation_revisions.c.revision,
            ),
        )
        .where(operations.c.id == related_operation_id)
        .order_by(operation_components.c.id)
    )
    return [RelatedComponent(*row) for row in rows]


async def insert_link(
    session: AsyncSession,
    owner: OwnerId,
    charge_id: UUID,
    revision_id: UUID,
    related_operation_id: UUID,
    component_id: UUID | None,
) -> None:
    """Link a charge's revision to its related operation, and to the component it
    books, if any. Another owner's operation breaks the link's foreign key."""
    await session.execute(
        insert(operation_links).values(
            owner_id=owner,
            id=new_id(),
            operation_id=charge_id,
            revision_id=revision_id,
            related_operation_id=related_operation_id,
            component_id=component_id,
            relation=BOOKED_SEPARATELY,
        )
    )


async def insert_lots(
    session: AsyncSession,
    owner: OwnerId,
    operation_id: UUID,
    opened: Sequence[OpenedLot],
) -> None:
    """Each lot the operation opens, with the operation as its origin."""
    await session.execute(
        insert(lots),
        [
            {
                "owner_id": owner,
                "id": opened_lot.id,
                "asset_id": opened_lot.asset_id,
                "origin_operation_id": operation_id,
                "acquired_on": opened_lot.lot.acquired_on,
                "original_quantity": opened_lot.lot.original_quantity,
                "cost_amount": opened_lot.lot.cost_amount,
                "cost_currency": opened_lot.lot.cost_currency,
                "fee_amount": opened_lot.lot.fee_amount,
                "cost_status": "known",
            }
            for opened_lot in opened
        ],
    )


async def insert_snapshot(
    session: AsyncSession,
    owner: OwnerId,
    snapshot_id: UUID,
    record: RecordSnapshot,
    *,
    import_job_id: UUID | None = None,
    recorded_at: datetime | None = None,
) -> None:
    """Write the snapshot, recorded at ``recorded_at`` or else as it is written.

    The clock is read at the write, which comes under its account's lock, so of
    two observations of one day the one written later ranks later, whichever
    transaction began first. ``now()`` is the start of the transaction.
    """
    await session.execute(
        insert(balance_snapshots).values(
            owner_id=owner,
            id=snapshot_id,
            account_id=record.account_id,
            asset_id=record.asset_id,
            observed_on=record.observed_on,
            quantity=record.quantity,
            available=record.available,
            blocked=record.blocked,
            restricted=record.restricted,
            in_transit=record.in_transit,
            purpose=record.purpose,
            document_date=record.document_date,
            source=record.source,
            supersedes_id=record.supersedes_id,
            reason=record.reason,
            recorded_at=func.clock_timestamp() if recorded_at is None else recorded_at,
            **_recorded_from(import_job_id),
        )
    )


async def copy_evidence(
    session: AsyncSession, owner: OwnerId, snapshot_id: UUID, copy_id: UUID
) -> None:
    """Link the evidence of a snapshot to the one that repeats it too."""
    supporting = await session.scalars(
        select(evidence_links.c.evidence_ref_id)
        .where(evidence_links.c.balance_snapshot_id == snapshot_id)
        .order_by(evidence_links.c.evidence_ref_id)
    )
    links = [
        {
            "owner_id": owner,
            "id": new_id(),
            "evidence_ref_id": evidence_ref_id,
            "target_kind": "balance_snapshot",
            "balance_snapshot_id": copy_id,
        }
        for evidence_ref_id in supporting
    ]
    if links:
        await session.execute(insert(evidence_links), links)


async def is_snapshot_active(session: AsyncSession, snapshot_id: UUID) -> bool | None:
    """Whether no other snapshot supersedes it, or ``None`` if the owner has none
    with this ID."""
    return await session.scalar(
        select(_not_superseded()).where(balance_snapshots.c.id == snapshot_id)
    )


async def is_operation_active(session: AsyncSession, operation_id: UUID) -> bool | None:
    """Whether it isn't voided, or ``None`` if the owner has none with this ID."""
    return await session.scalar(
        select(operations.c.status == "active").where(operations.c.id == operation_id)
    )


async def snapshots(
    session: AsyncSession, *, account_id: UUID | None, asset_id: UUID | None
) -> list[StoredSnapshot]:
    """Every balance snapshot of the account and the asset, superseded ones too, by
    account, asset, day and ID. A filter left out matches every account or asset."""
    query = select(balance_snapshots)
    if account_id is not None:
        query = query.where(balance_snapshots.c.account_id == account_id)
    if asset_id is not None:
        query = query.where(balance_snapshots.c.asset_id == asset_id)
    return await _stored(session, query)


async def snapshots_around(
    session: AsyncSession, account_id: UUID, asset_id: UUID, ids: Collection[UUID]
) -> list[StoredSnapshot]:
    """The account's active openings of the asset, its snapshots of ``ids``, and
    those that supersede them: all that checking or describing those snapshots
    needs, without the rest of the history. By day and ID."""
    around = [_active_opening()]
    if ids:
        around.extend(
            [
                balance_snapshots.c.id.in_(ids),
                balance_snapshots.c.supersedes_id.in_(ids),
            ]
        )
    return await _stored(
        session,
        select(balance_snapshots).where(
            balance_snapshots.c.account_id == account_id,
            balance_snapshots.c.asset_id == asset_id,
            or_(*around),
        ),
    )


async def active_openings(
    session: AsyncSession, account_id: UUID, asset_id: UUID
) -> list[Snapshot]:
    """The account's active openings of the asset: at most one, as recording a
    snapshot keeps it. Superseded rows and statements are left out."""
    rows = await session.execute(
        select(balance_snapshots).where(
            balance_snapshots.c.account_id == account_id,
            balance_snapshots.c.asset_id == asset_id,
            _active_opening(),
        )
    )
    return [_snapshot(row) for row in rows]


def _active_opening() -> ColumnElement[bool]:
    """An opening no other snapshot supersedes."""
    return and_(balance_snapshots.c.purpose == "opening", _not_superseded())


def _not_superseded() -> ColumnElement[bool]:
    superseding = balance_snapshots.alias("superseding")
    return ~(
        select(superseding.c.id)
        .where(superseding.c.supersedes_id == balance_snapshots.c.id)
        .exists()
    )


async def _stored(session: AsyncSession, query: Select[Any]) -> list[StoredSnapshot]:
    rows = await session.execute(
        query.order_by(
            balance_snapshots.c.account_id,
            balance_snapshots.c.asset_id,
            balance_snapshots.c.observed_on,
            balance_snapshots.c.id,
        )
    )
    return [
        StoredSnapshot(
            _snapshot(row),
            row.account_id,
            row.asset_id,
            row.available,
            row.blocked,
            row.restricted,
            row.in_transit,
            row.document_date,
            row.source,
            row.reason,
            row.import_job_id,
        )
        for row in rows
    ]


def _snapshot(row: Row[*tuple[Any, ...]]) -> Snapshot:
    """The observation the core reads, its blocked part as the breakdown says it."""
    stated = StatedParts(row.available, row.blocked, row.restricted, row.in_transit)
    return Snapshot(
        row.id,
        row.observed_on,
        row.quantity,
        row.purpose,
        row.recorded_at,
        row.supersedes_id,
        stated.completed(row.quantity).blocked,
    )


async def posting_accounts(
    session: AsyncSession, account_ids: Collection[UUID]
) -> dict[UUID, PostingAccount]:
    """Each of ``account_ids`` the owner has. Another owner's account is invisible."""
    rows = await session.execute(
        select(
            accounts.c.id,
            accounts.c.opened_on,
            accounts.c.closed_on,
            accounts.c.tracking_mode,
            accounts.c.allow_negative,
        ).where(accounts.c.id.in_(account_ids))
    )
    return {
        row.id: PostingAccount(
            row.opened_on, row.closed_on, row.tracking_mode, row.allow_negative
        )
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


async def held_through(
    session: AsyncSession, asset_id: UUID, days: Mapping[UUID, date]
) -> dict[UUID, HeldThrough]:
    """What each account's current legs of the asset bring up to the end of its day
    in ``days``, summed in one query. Moves between buckets are left out, as for
    lots. The accounts and days go as two arrays, however many there are."""
    if not days:
        return {}
    accounts_and_days = (
        func.unnest(
            literal(list(days), ARRAY(Uuid)), literal(list(days.values()), ARRAY(Date))
        )
        .table_valued(column("account_id", Uuid), column("day", Date))
        .render_derived(name="anchors")
    )
    rows = await session.execute(
        select(
            accounts_and_days.c.account_id,
            func.sum(movements.c.quantity).label("quantity"),
        )
        .join_from(
            accounts_and_days,
            movements,
            and_(
                movements.c.account_id == accounts_and_days.c.account_id,
                movements.c.effective_on <= accounts_and_days.c.day,
            ),
        )
        .where(
            movements.c.is_current,
            movements.c.asset_id == asset_id,
            movements.c.role.not_in(BETWEEN_BUCKETS),
        )
        .group_by(accounts_and_days.c.account_id)
    )
    summed = {row.account_id: row.quantity for row in rows}
    return {
        account_id: HeldThrough(day, summed.get(account_id, Decimal(0)))
        for account_id, day in days.items()
    }


async def holding_nets(
    session: AsyncSession,
    holdings: Collection[tuple[UUID, UUID]],
    *,
    through: date,
) -> list[AccountMovement]:
    """Each bucket's net per day of the current legs of each (account, asset) of
    ``holdings`` up to the end of ``through``, by account, asset and day.

    The pairs go as two arrays, so any number of them takes the same parameters.
    """
    if not holdings:
        return []
    pairs = list(holdings)
    asked = (
        func.unnest(
            literal([account_id for account_id, _ in pairs], ARRAY(Uuid)),
            literal([asset_id for _, asset_id in pairs], ARRAY(Uuid)),
        )
        .table_valued(column("account_id", Uuid), column("asset_id", Uuid))
        .render_derived(name="asked")
    )
    rows = await session.execute(
        select(
            movements.c.account_id,
            movements.c.asset_id,
            movements.c.bucket,
            movements.c.effective_on,
            func.sum(movements.c.quantity).label("quantity"),
        )
        .join_from(
            asked,
            movements,
            and_(
                movements.c.account_id == asked.c.account_id,
                movements.c.asset_id == asked.c.asset_id,
            ),
        )
        .where(movements.c.is_current, movements.c.effective_on <= through)
        .group_by(
            movements.c.account_id,
            movements.c.asset_id,
            movements.c.bucket,
            movements.c.effective_on,
        )
        .order_by(
            movements.c.account_id,
            movements.c.asset_id,
            movements.c.effective_on,
            movements.c.bucket,
        )
    )
    return [
        AccountMovement(
            row.account_id, row.asset_id, row.bucket, row.effective_on, row.quantity
        )
        for row in rows
    ]


async def leg_days(
    session: AsyncSession, account_id: UUID
) -> tuple[date | None, date | None]:
    """The days of the account's earliest and latest current legs, if it has any."""
    first, last = (
        await session.execute(
            select(
                func.min(movements.c.effective_on), func.max(movements.c.effective_on)
            ).where(movements.c.is_current, movements.c.account_id == account_id)
        )
    ).one()
    return first, last


async def snapshot_days(
    session: AsyncSession, account_id: UUID
) -> tuple[date | None, date | None]:
    """The days of the account's earliest and latest active balance snapshots, if
    it has any. A superseded snapshot is no longer a fact of the account."""
    superseding = balance_snapshots.alias("superseding")
    first, last = (
        await session.execute(
            select(
                func.min(balance_snapshots.c.observed_on),
                func.max(balance_snapshots.c.observed_on),
            ).where(
                balance_snapshots.c.account_id == account_id,
                ~select(superseding.c.id)
                .where(superseding.c.supersedes_id == balance_snapshots.c.id)
                .exists(),
            )
        )
    ).one()
    return first, last


async def find_operation(
    session: AsyncSession, operation_id: UUID
) -> OperationDetail | None:
    found = await _operations(
        session, _OPERATIONS.where(operations.c.id == operation_id)
    )
    if not found:
        return None
    [operation] = found
    rows = await session.execute(
        select(
            operation_revisions.c.revision,
            operation_revisions.c.kind,
            operation_revisions.c.type,
            operation_revisions.c.reason,
            operation_revisions.c.recorded_at,
            operation_revisions.c.payload,
            assets.c.fiat_code,
        )
        .outerjoin_from(
            operation_revisions,
            assets,
            assets.c.id
            == operation_revisions.c.payload["cash_asset_id"].astext.cast(Uuid),
        )
        .where(operation_revisions.c.operation_id == operation_id)
        .order_by(operation_revisions.c.revision)
    )
    return OperationDetail(
        id=operation.id,
        type=operation.type,
        status=operation.status,
        revision=operation.revision,
        occurred_on=operation.occurred_on,
        movements=operation.movements,
        revisions=tuple(Revision(*row) for row in rows),
    )


async def evidence_of(
    session: AsyncSession,
    kind: Literal["operation", "balance_snapshot"],
    record_ids: Collection[UUID],
) -> defaultdict[UUID, list[Evidence]]:
    """What documents say of each record, by import, in the document's order: the
    IDs are in the order an import wrote them."""
    record_id = evidence_links.c[f"{kind}_id"]
    rows = await session.execute(
        select(
            record_id,
            evidence_refs.c.job_id,
            evidence_refs.c.fields,
            evidence_refs.c.excerpt,
            document_fragments.c.locator,
            document_fragments.c.page,
            document_fragments.c.bbox,
            document_fragments.c.sheet,
            document_fragments.c.cell_range,
            document_fragments.c.row_start,
            document_fragments.c.row_end,
        )
        .join_from(
            evidence_links,
            evidence_refs,
            evidence_refs.c.id == evidence_links.c.evidence_ref_id,
        )
        .join(
            document_fragments, document_fragments.c.id == evidence_refs.c.fragment_id
        )
        .where(record_id == any_(_ids(record_ids)))
        .order_by(evidence_refs.c.id)
    )
    found: defaultdict[UUID, list[Evidence]] = defaultdict(list)
    for record, *evidence in rows:
        found[record].append(Evidence(*evidence))
    return found


async def list_operations(
    session: AsyncSession,
    *,
    account_id: UUID | None,
    asset_id: UUID | None,
    lot_id: UUID | None,
    operation_type: str | None,
    from_date: date | None,
    to_date: date | None,
    include_voided: bool,
    order: SortOrder,
    after: tuple[date, UUID] | None,
    limit: int,
) -> list[Operation]:
    """Up to ``limit + 1`` operations after ``after``, by (occurred_on, id) in
    ``order``.

    An account, an asset and a lot match an operation through one current leg that
    meets all of them, so an account finds the transfers it sent and those it
    received. With ``include_voided`` they match a voided operation, which has no
    current leg, through one of the legs it stated last.
    """
    query = _OPERATIONS
    matching_legs = select(movements.c.id).where(
        movements.c.operation_id == operations.c.id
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
        stated_last = movements.c.revision_id == _LAST_STATED_REVISION
        # ``include_voided`` is sent as a parameter, so the condition is an OR either
        # way. PostgreSQL turns an EXISTS on its own into a join, and may then read
        # every owner's operations, or the account's legs again for each operation.
        # In an OR it reads the operations in their order, and each leg once.
        query = query.where(
            or_(
                matching_legs.where(movements.c.is_current).exists(),
                and_(
                    literal(include_voided),
                    operations.c.status == "voided",
                    matching_legs.where(stated_last).exists(),
                ),
            )
        )
    if operation_type is not None:
        query = query.where(operations.c.type == operation_type)
    if from_date is not None:
        query = query.where(operations.c.occurred_on >= from_date)
    if to_date is not None:
        query = query.where(operations.c.occurred_on <= to_date)
    query = ordered_after(
        query, (operations.c.occurred_on, operations.c.id), order, after
    )
    return await _operations(session, query.limit(limit + 1))


async def holdings_as_of(
    session: AsyncSession,
    *,
    account_id: UUID | None,
    asset_id: UUID | None,
    through: date,
) -> tuple[list[AccountMovement], list[TransitHolding]]:
    """The current legs at ledger-mode accounts up to the end of ``through``, by
    account and asset, and what each transfer holds in transit then.

    One statement, so both see the same committed postings: a transfer committed
    between two would count its units at its sender and in transit. A snapshot-mode
    balance comes from its observations, never from its legs
    (docs/accounting.md#snapshot-mode). A transit holder is no account's, so
    ``account_id`` leaves it out. A transfer that holds nothing then, not yet sent
    or already received, is left out too.
    """
    filters = [movements.c.is_current, movements.c.effective_on <= through]
    if account_id is not None:
        filters.append(movements.c.account_id == account_id)
    if asset_id is not None:
        filters.append(movements.c.asset_id == asset_id)
    no_id, no_day = literal(None, Uuid), literal(None, Date)
    at_accounts = (
        select(
            movements.c.account_id,
            no_id.label("operation_id"),
            movements.c.asset_id,
            movements.c.bucket,
            movements.c.effective_on,
            movements.c.quantity,
            no_id.label("from_account_id"),
            no_id.label("to_account_id"),
            no_day.label("sent_on"),
        )
        .join_from(movements, accounts, movements.c.account_id == accounts.c.id)
        .where(*filters, accounts.c.tracking_mode == "ledger")
    )
    sent = (
        select(
            movements.c.operation_id,
            movements.c.revision_id,
            movements.c.asset_id,
            func.sum(movements.c.quantity).label("quantity"),
        )
        .where(*filters, movements.c.holder_kind == "transit")
        .group_by(
            movements.c.operation_id, movements.c.revision_id, movements.c.asset_id
        )
        .having(func.sum(movements.c.quantity) != 0)
        .subquery()
    )
    # The transfer's ends are facts of its current revision: a pending transfer has
    # no leg at its receiver yet.
    transfer = operation_revisions.c.payload
    in_transit = select(
        no_id.label("account_id"),
        sent.c.operation_id,
        sent.c.asset_id,
        literal("in_transit").label("bucket"),
        no_day.label("effective_on"),
        sent.c.quantity,
        transfer["from_account_id"].astext.cast(Uuid),
        transfer["to_account_id"].astext.cast(Uuid),
        transfer["sent_on"].astext.cast(Date),
    ).join_from(
        sent, operation_revisions, operation_revisions.c.id == sent.c.revision_id
    )
    held = union_all(at_accounts, in_transit).subquery()
    rows = (
        await session.execute(
            select(held).order_by(
                held.c.account_id, held.c.asset_id, held.c.operation_id
            )
        )
    ).all()
    legs = [
        AccountMovement(
            row.account_id, row.asset_id, row.bucket, row.effective_on, row.quantity
        )
        for row in rows
        if row.account_id is not None
    ]
    transfers = [
        TransitHolding(
            TransitTransfer(
                row.operation_id, row.from_account_id, row.to_account_id, row.sent_on
            ),
            row.asset_id,
            row.quantity,
        )
        for row in rows
        if row.account_id is None
    ]
    return legs, transfers


async def lot_legs(
    session: AsyncSession, asset_id: UUID, account_id: UUID, *, through: date
) -> list[HeldLeg[UUID]]:
    """The asset's current legs at the account up to the end of ``through``, each
    with its operation and the lot portions it carries.

    A snapshot-mode account's legs are unmeasured: its balance comes from its
    observations, never from its legs (``measures_holdings``). A move between
    buckets changes nothing a lot accounts for, so it is left out.
    """
    rows = (
        await session.execute(
            select(
                movements.c.id,
                movements.c.operation_id,
                movements.c.quantity,
                movements.c.effective_on,
                movements.c.lot_status,
                accounts.c.tracking_mode,
                lot_allocations.c.lot_id,
                lot_allocations.c.quantity.label("allocated"),
                lot_allocations.c.basis,
            )
            .join_from(
                movements,
                lot_allocations,
                lot_allocations.c.movement_id == movements.c.id,
                isouter=True,
            )
            .join_from(movements, accounts, movements.c.account_id == accounts.c.id)
            .where(
                movements.c.is_current,
                movements.c.asset_id == asset_id,
                movements.c.account_id == account_id,
                movements.c.effective_on <= through,
                movements.c.role.not_in(BETWEEN_BUCKETS),
            )
            .order_by(movements.c.id, lot_allocations.c.id)
        )
    ).all()
    held: list[HeldLeg[UUID]] = []
    for _, grouped in groupby(rows, attrgetter("id")):
        allocations = list(grouped)
        leg = allocations[0]
        lotted = [row for row in allocations if row.lot_id is not None]
        held.append(
            HeldLeg(
                account_id,
                leg.quantity,
                leg.effective_on,
                tuple(LotPortion(row.lot_id, row.allocated) for row in lotted),
                leg.lot_status,
                measures_holdings(leg.tracking_mode),
                operation_id=leg.operation_id,
                inferred=any(row.basis == "single_candidate" for row in lotted),
            )
        )
    return held


async def lot_holdings(
    session: AsyncSession,
    asset_id: UUID,
    *,
    through: date,
    account_id: UUID | None = None,
) -> list[HeldLeg[StoredHolder]]:
    """The asset's current legs up to the end of ``through``, summed per holder,
    lot status and tracking mode, with the lot portions they carry summed per lot.

    Summed in the query, so a long history comes back as a few rows; the sums give
    the same portions as the legs would (``lot_portions_as_of``). With
    ``account_id``, only that account's. Moves between buckets are left out.
    """
    query = (
        select(
            movements.c.id,
            movements.c.account_id,
            case((movements.c.account_id.is_(None), movements.c.operation_id)).label(
                "transfer_id"
            ),
            movements.c.quantity,
            movements.c.lot_status,
            accounts.c.tracking_mode,
        )
        .join_from(
            movements, accounts, movements.c.account_id == accounts.c.id, isouter=True
        )
        .where(
            movements.c.is_current,
            movements.c.asset_id == asset_id,
            movements.c.effective_on <= through,
            movements.c.role.not_in(BETWEEN_BUCKETS),
        )
    )
    if account_id is not None:
        query = query.where(movements.c.account_id == account_id)
    legs = query.cte("legs")
    holding = (
        legs.c.account_id,
        legs.c.transfer_id,
        legs.c.lot_status,
        legs.c.tracking_mode,
    )
    # One statement, so the totals and the lots' portions see one snapshot: a
    # posting committed between two statements would pair old with new.
    rows = (
        await session.execute(
            union_all(
                select(
                    *holding,
                    literal(None, Uuid).label("lot_id"),
                    func.sum(legs.c.quantity).label("quantity"),
                ).group_by(*holding),
                select(
                    *holding,
                    lot_allocations.c.lot_id,
                    func.sum(lot_allocations.c.quantity),
                )
                .join_from(
                    legs, lot_allocations, lot_allocations.c.movement_id == legs.c.id
                )
                .group_by(*holding, lot_allocations.c.lot_id),
            )
        )
    ).all()
    totals = [row for row in rows if row.lot_id is None]
    portions: defaultdict[tuple[Any, ...], list[LotPortion]] = defaultdict(list)
    for row in rows:
        if row.lot_id is not None:
            portions[tuple(row[:4])].append(LotPortion(row.lot_id, row.quantity))
    return [
        HeldLeg(
            AccountHolder(row.account_id)
            if row.account_id is not None
            else TransitHolder(row.transfer_id),
            row.quantity,
            through,
            tuple(portions[tuple(row[:4])]),
            row.lot_status,
            measures_holdings(row.tracking_mode),
        )
        for row in totals
    ]


async def find_lots(
    session: AsyncSession, lot_ids: Collection[UUID]
) -> dict[UUID, Lot]:
    rows = await session.execute(
        select(
            lots.c.id,
            lots.c.origin_operation_id,
            lots.c.acquired_on,
            lots.c.original_quantity,
            lots.c.cost_amount,
            lots.c.cost_currency,
            lots.c.fee_amount,
            lots.c.cost_status,
        ).where(lots.c.id.in_(lot_ids))
    )
    return {row.id: Lot(*row) for row in rows}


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
    leg_ids = [leg.id for leg in legs]
    components = await _components(session, leg_ids)
    carried = await _leg_lots(session, leg_ids)
    legs_by_operation: defaultdict[UUID, list[PostedLeg]] = defaultdict(list)
    for leg in legs:
        legs_by_operation[leg.operation_id].append(
            _leg(leg, components.get(leg.id, ()), carried.get(leg.id, ()))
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


async def _leg_lots(
    session: AsyncSession, leg_ids: Sequence[UUID]
) -> dict[UUID, tuple[LegLot, ...]]:
    """The lot portions each leg carries, in the order they were written."""
    rows = (
        await session.execute(
            select(
                lot_allocations.c.movement_id,
                lot_allocations.c.lot_id,
                lot_allocations.c.quantity,
                lot_allocations.c.basis,
            )
            .where(lot_allocations.c.movement_id.in_(leg_ids))
            .order_by(lot_allocations.c.movement_id, lot_allocations.c.id)
        )
    ).all()
    return {
        leg_id: tuple(LegLot(row.lot_id, row.quantity, row.basis) for row in carried)
        for leg_id, carried in groupby(rows, attrgetter("movement_id"))
    }


def _holder(row: Row[*tuple[Any, ...]]) -> StoredHolder:
    """A leg with no account is held by its own transfer's transit holder."""
    if row.account_id is None:
        return TransitHolder(row.operation_id)
    return AccountHolder(row.account_id)


def _leg(
    row: Row[*tuple[Any, ...]],
    components: tuple[Component, ...],
    carried: tuple[LegLot, ...],
) -> PostedLeg:
    return PostedLeg(
        leg_no=row.leg_no,
        holder=_holder(row),
        asset_id=row.asset_id,
        bucket=row.bucket,
        quantity=row.quantity,
        effective_on=row.effective_on,
        role=row.role,
        components=components,
        lots=carried,
        lot_status=row.lot_status,
    )


# What a RecordedLeg is read from. Its operation's type is its revision's.
_RECORDED_LEG = (
    movements.c.operation_id,
    movements.c.account_id,
    movements.c.asset_id,
    movements.c.quantity,
    movements.c.effective_on,
    movements.c.role,
    movements.c.leg_no,
    movements.c.revision_id,
)


async def legs_of_quantities(
    session: AsyncSession, searched: Sequence[SearchedQuantity]
) -> list[RecordedLeg]:
    """The current legs of active operations that move a searched quantity on one
    of its days."""
    wanted = _wanted(searched)
    moving = and_(
        movements.c.account_id == wanted.c.account_id,
        movements.c.asset_id == wanted.c.asset_id,
        movements.c.quantity == wanted.c.quantity,
        movements.c.effective_on.between(wanted.c.first_day, wanted.c.last_day),
    )
    return await _recorded_legs(
        session, select(*_RECORDED_LEG).join_from(wanted, movements, moving)
    )


async def legs_of_operations(
    session: AsyncSession, operation_ids: Collection[UUID]
) -> list[RecordedLeg]:
    """Every current leg of those of ``operation_ids`` that are active."""
    return await _recorded_legs(
        session,
        select(*_RECORDED_LEG).where(
            movements.c.operation_id == any_(_ids(operation_ids))
        ),
    )


async def _recorded_legs(
    session: AsyncSession, query: Select[*tuple[Any, ...]]
) -> list[RecordedLeg]:
    """The current legs ``query`` selects, of active operations.

    Each table is looked up on its own, by an array of IDs. Joined, a table that just
    grew is read once for each leg while the planner has no statistics of it
    (docs/import-pipeline.md#matching-after-a-bulk-commit). A leg's type is its
    revision's, which never changes, so an operation corrected between the lookups is
    still read as it was. One voided between them is left out.
    """
    legs = (await session.execute(query.where(movements.c.is_current))).all()
    active = await _active_operations(session, {leg.operation_id for leg in legs})
    revisions = await session.execute(
        select(operation_revisions.c.id, operation_revisions.c.type).where(
            operation_revisions.c.id == any_(_ids({leg.revision_id for leg in legs}))
        )
    )
    types = {row.id: row.type for row in revisions}
    return [
        RecordedLeg(
            leg.operation_id,
            leg.account_id,
            leg.asset_id,
            leg.quantity,
            leg.effective_on,
            leg.role,
            leg.leg_no,
            types[leg.revision_id],
        )
        for leg in legs
        if leg.operation_id in active
    ]


async def _active_operations(
    session: AsyncSession, operation_ids: Collection[UUID]
) -> set[UUID]:
    """Those of ``operation_ids`` that aren't voided."""
    return set(
        await session.scalars(
            select(operations.c.id).where(
                operations.c.id == any_(_ids(operation_ids)),
                operations.c.status == "active",
            )
        )
    )


async def operations_with_external_ids(
    session: AsyncSession,
    source_system: str,
    external_ids: Sequence[tuple[UUID, str]],
) -> set[UUID]:
    """The operations that ``source_system`` gives one of ``external_ids``, each
    an account and its ID there."""
    wanted = (
        func.unnest(
            literal([account for account, _ in external_ids], ARRAY(Uuid)),
            literal([external for _, external in external_ids], ARRAY(Text)),
        )
        .table_valued(column("account_id", Uuid), column("external_id", Text))
        .render_derived(name="wanted")
    )
    return set(
        await session.scalars(
            select(operation_sources.c.operation_id).join_from(
                wanted,
                operation_sources,
                and_(
                    operation_sources.c.account_id == wanted.c.account_id,
                    operation_sources.c.source_system == source_system,
                    operation_sources.c.external_id == wanted.c.external_id,
                ),
            )
        )
    )


async def external_ids_of(
    session: AsyncSession, source_system: str, operation_ids: Collection[UUID]
) -> list[SourceRef]:
    """Every external ID ``source_system`` gives those operations."""
    rows = await session.execute(
        select(
            operation_sources.c.operation_id,
            operation_sources.c.account_id,
            operation_sources.c.external_id,
        ).where(
            operation_sources.c.operation_id == any_(_ids(operation_ids)),
            operation_sources.c.source_system == source_system,
        )
    )
    return [SourceRef(*row) for row in rows]


async def record_external_ids(
    session: AsyncSession,
    owner: OwnerId,
    source_system: str,
    sources: Sequence[SourceRef],
) -> None:
    """The external IDs of operations at their accounts. The first operation to have
    an ID keeps it: banks give a payment and its fee one, and an ID names one
    operation of its account."""
    if not sources:
        return
    await session.execute(
        upsert(operation_sources).on_conflict_do_nothing(
            index_elements=["owner_id", "account_id", "source_system", "external_id"]
        ),
        [
            {
                "owner_id": owner,
                "id": new_id(),
                "operation_id": source.operation_id,
                "account_id": source.account_id,
                "source_system": source_system,
                "external_id": source.external_id,
            }
            for source in sources
        ],
    )


async def recorded_transfer(session: AsyncSession, operation_id: UUID) -> Transfer:
    """The facts of a transfer's current revision, for a correction to restate."""
    payload = await session.scalar(
        select(operation_revisions.c.payload)
        .join(
            operations,
            and_(
                operations.c.id == operation_revisions.c.operation_id,
                operations.c.current_revision == operation_revisions.c.revision,
            ),
        )
        .where(operations.c.id == operation_id)
    )
    return _TRANSFER.validate_python(payload)


async def pending_transfers(
    session: AsyncSession, searched: Sequence[SearchedQuantity]
) -> list[PendingTransfer]:
    """The active transfers to a searched account, sent on one of its days and not
    received: their units are in transit, and the revision that sent them names the
    receiver.

    Looked up table by table, as ``_recorded_legs`` is. ``revision`` is the one whose
    facts were read, so a receipt is never taken against a later correction.
    """
    wanted = _wanted(searched)
    transfer = operation_revisions.c.payload
    # A receipt searches a quantity above zero, which only the sending's leg into
    # transit has while a transfer is pending.
    in_transit = and_(
        movements.c.account_id.is_(None),
        movements.c.asset_id == wanted.c.asset_id,
        movements.c.quantity == wanted.c.quantity,
        movements.c.effective_on.between(wanted.c.first_day, wanted.c.last_day),
    )
    legs = (
        await session.execute(
            select(
                movements.c.operation_id,
                movements.c.revision_id,
                wanted.c.account_id,
                movements.c.asset_id,
                movements.c.quantity,
                movements.c.effective_on,
            )
            .join_from(wanted, movements, in_transit)
            .where(movements.c.is_current)
        )
    ).all()
    active = await _active_operations(session, {leg.operation_id for leg in legs})
    unreceived = await session.execute(
        select(
            operation_revisions.c.id,
            operation_revisions.c.revision,
            transfer["from_account_id"].astext.cast(Uuid).label("sender"),
            transfer["to_account_id"].astext.cast(Uuid).label("receiver"),
        ).where(
            operation_revisions.c.id == any_(_ids({leg.revision_id for leg in legs})),
            transfer["received_on"].astext.is_(None),
        )
    )
    sendings = {row.id: row for row in unreceived}
    return [
        PendingTransfer(
            leg.operation_id,
            sending.revision,
            sending.sender,
            leg.account_id,
            leg.asset_id,
            leg.quantity,
            leg.effective_on,
        )
        for leg in legs
        if leg.operation_id in active
        and (sending := sendings.get(leg.revision_id)) is not None
        and sending.receiver == leg.account_id
    ]


async def active_snapshots(
    session: AsyncSession,
    searched: Sequence[SearchedQuantity],
    snapshot_ids: Collection[UUID],
) -> list[RecordedSnapshot]:
    """The snapshots no other supersedes that state a searched quantity on one of
    its days, or are one of ``snapshot_ids``.

    Which of them are superseded is looked up afterwards, for the reason
    ``_recorded_legs`` gives, so one superseded meanwhile is left out.
    """
    wanted = _wanted(searched)
    stating = and_(
        balance_snapshots.c.account_id == wanted.c.account_id,
        balance_snapshots.c.asset_id == wanted.c.asset_id,
        balance_snapshots.c.quantity == wanted.c.quantity,
        balance_snapshots.c.observed_on.between(wanted.c.first_day, wanted.c.last_day),
    )
    columns = (
        balance_snapshots.c.id,
        balance_snapshots.c.account_id,
        balance_snapshots.c.asset_id,
        balance_snapshots.c.quantity,
        balance_snapshots.c.observed_on,
    )
    rows = await session.execute(
        union(
            select(*columns).join_from(wanted, balance_snapshots, stating),
            select(*columns).where(balance_snapshots.c.id == any_(_ids(snapshot_ids))),
        )
    )
    found = [RecordedSnapshot(*row) for row in rows]
    superseded = set(
        await session.scalars(
            select(balance_snapshots.c.supersedes_id).where(
                balance_snapshots.c.supersedes_id
                == any_(_ids([snapshot.id for snapshot in found]))
            )
        )
    )
    return [snapshot for snapshot in found if snapshot.id not in superseded]


def _wanted(searched: Sequence[SearchedQuantity]) -> TableValuedAlias:
    """The searched quantities as a table, from one array parameter a column."""
    return (
        func.unnest(
            literal([each.account_id for each in searched], ARRAY(Uuid)),
            literal([each.asset_id for each in searched], ARRAY(Uuid)),
            literal([each.quantity for each in searched], ARRAY(Quantity)),
            literal([each.first_day for each in searched], ARRAY(Date)),
            literal([each.last_day for each in searched], ARRAY(Date)),
        )
        .table_valued(
            column("account_id", Uuid),
            column("asset_id", Uuid),
            column("quantity", Quantity),
            column("first_day", Date),
            column("last_day", Date),
        )
        .render_derived(name="wanted")
    )


def _ids(ids: Collection[UUID]) -> BindParameter[Sequence[UUID]]:
    """One array parameter: an IN list takes one per ID, of at most 65,535."""
    return literal(list(ids), ARRAY(Uuid))

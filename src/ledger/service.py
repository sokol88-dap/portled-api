"""Ledger use cases, each in the caller's owner transaction.

A command that names another owner's account or asset breaks a composite foreign
key, as one that names a missing record does, so both are ``NotFound``.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from http import HTTPStatus
from itertools import groupby
from operator import attrgetter
from typing import Final
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.catalog import repository as catalog
from src.common.errors import (
    AMBIGUOUS_ASSET,
    EXTRA_FORBIDDEN,
    MISSING,
    UNKNOWN_CURRENCY,
    InvalidField,
    NotFound,
)
from src.common.ids import OwnerId
from src.db.errors import (
    FOREIGN_KEY_VIOLATION,
    refused_writes,
    sqlstate,
    violated_constraint,
)
from src.db.uow import UnitOfWork
from src.ledger import idempotency, posting_handler, repository, schemas
from src.ledger.core.balances import (
    Reconciliation,
    active_snapshots,
    reconcile_checkpoints,
    select_anchor,
)
from src.ledger.core.commands import Command, FiatAsset
from src.ledger.core.corrections import Correction
from src.ledger.idempotency import Reply, keyed_post
from src.ledger.repository import AccountMovement, PostingAccount, StoredSnapshot

# The status a posted operation or correction is answered with. Its idempotency
# key keeps it.
POSTED = HTTPStatus.CREATED

# Where an import is, below the path prefix a proxy may serve the API under. A piece
# of evidence links to its import's file.
IMPORTS_URL: Final = "/api/v1/imports"

# The references a command sends: each one is the caller's own record or none.
_SENT_REFERENCES = frozenset(
    {
        "fk_movements_owner_id_account_id_accounts",
        "fk_movements_owner_id_asset_id_assets",
        "fk_operation_components_owner_id_account_id_accounts",
        "fk_operation_components_owner_id_asset_id_assets",
        # A buy writes the lot it opens before its legs.
        "fk_lots_owner_id_asset_id_assets",
        # A lot of another asset is as unknown here as a missing one.
        "fk_lot_allocations_owner_id_lot_id_asset_id_lots",
        "fk_balance_snapshots_owner_id_asset_id_assets",
        "fk_operation_links_owner_id_related_operation_id_operations",
    }
)


@dataclass(frozen=True, slots=True)
class SnapshotEntry:
    """A recorded snapshot, whether it is active, and, for an active statement at a
    ledger-mode account, how it reconciles with the ledger. ``evidence`` is what
    imported documents say of it."""

    id: UUID
    account_id: UUID
    asset_id: UUID
    observed_on: date
    quantity: Decimal
    available: Decimal | None
    blocked: Decimal | None
    restricted: Decimal | None
    in_transit: Decimal | None
    purpose: str
    document_date: date | None
    source: str
    supersedes_id: UUID | None
    reason: str | None
    active: bool
    reconciliation: Reconciliation | None
    evidence: list[schemas.RecordEvidence]


async def create_operation(
    uow: UnitOfWork,
    owner: OwnerId,
    request: schemas.OperationRequest,
    idempotency_key: str | None = None,
) -> Reply:
    """Post the operation, or replay the reply its key already has.

    The key, the operation and the reply commit together (ADR-0013).
    """
    keyed = keyed_post("/operations", idempotency_key, request)
    async with refused_writes(_refusal), uow.owner_transaction(owner) as session:
        replayed = await idempotency.claim(session, owner, keyed)
        if replayed is not None:
            return replayed
        command = await _command(session, owner, request)
        operation_id = await posting_handler.post_operation(session, owner, command)
        posted = _found(await repository.find_operation(session, operation_id))
        # As FastAPI would write it: by alias, so a replay matches the documented body.
        operation = schemas.Operation.model_validate(posted).model_dump(
            mode="json", by_alias=True
        )
        reply = Reply(POSTED, operation)
        await idempotency.record(session, owner, keyed, reply)
        return reply


async def correct_operation(
    uow: UnitOfWork,
    owner: OwnerId,
    operation_id: UUID,
    request: schemas.CorrectionRequest,
    idempotency_key: str | None = None,
    imports_url: str = IMPORTS_URL,
) -> Reply:
    """Replace or void the operation as a new revision, or replay the reply its key
    already has. The key, the revision and the reply commit together (ADR-0013).
    The evidence in the reply links to files under ``imports_url``."""
    replacement = _replacement(request)
    path = f"/operations/{operation_id}/corrections"
    keyed = keyed_post(path, idempotency_key, request)
    async with refused_writes(_refusal), uow.owner_transaction(owner) as session:
        replayed = await idempotency.claim(session, owner, keyed)
        if replayed is not None:
            return replayed
        command = None
        if replacement is not None:
            command = await _command(session, owner, replacement)
        correction = Correction(request.expected_revision, request.reason, command)
        changes = await posting_handler.correct_operation(
            session, owner, operation_id, correction
        )
        corrected = await _detail(session, operation_id, imports_url)
        body = schemas.Correction.model_validate(
            {"operation": corrected, "balances": changes}, from_attributes=True
        ).model_dump(mode="json", by_alias=True)
        reply = Reply(POSTED, body)
        await idempotency.record(session, owner, keyed, reply)
        return reply


async def list_operations(
    uow: UnitOfWork,
    owner: OwnerId,
    filters: schemas.OperationFilters,
    after: tuple[date, UUID] | None,
) -> list[repository.Operation]:
    """Up to ``filters.limit + 1`` operations, so the caller can tell if more follow."""
    async with uow.owner_transaction(owner) as session:
        return await repository.list_operations(
            session,
            account_id=filters.account_id,
            asset_id=filters.asset_id,
            lot_id=filters.lot_id,
            operation_type=filters.type,
            from_date=filters.from_date,
            to_date=filters.to_date,
            after=after,
            limit=filters.limit,
        )


async def get_operation(
    uow: UnitOfWork,
    owner: OwnerId,
    operation_id: UUID,
    imports_url: str = IMPORTS_URL,
) -> schemas.OperationDetail:
    async with uow.owner_transaction(owner) as session:
        return await _detail(session, operation_id, imports_url)


async def _detail(
    session: AsyncSession, operation_id: UUID, imports_url: str
) -> schemas.OperationDetail:
    found = _found(await repository.find_operation(session, operation_id))
    evidence = await repository.evidence_of(session, "operation", {operation_id})
    detail = schemas.OperationDetail.model_validate(found)
    detail.evidence = _linked(evidence[operation_id], imports_url)
    return detail


def _linked(
    evidence: Iterable[repository.Evidence], imports_url: str
) -> list[schemas.RecordEvidence]:
    """Each piece with the address of the file it is in."""
    return [
        schemas.RecordEvidence(
            **asdict(each), file_url=f"{imports_url}/{each.import_id}/file"
        )
        for each in evidence
    ]


async def record_snapshot(
    uow: UnitOfWork, owner: OwnerId, request: schemas.SnapshotRequest
) -> SnapshotEntry:
    """Record the snapshot, and return it as the snapshot list shows it."""
    record = request.record()
    async with refused_writes(_refusal), uow.owner_transaction(owner) as session:
        snapshot_id = await posting_handler.record_snapshot(session, owner, record)
        # The account's lock keeps its snapshots and legs as they are until commit.
        around = await repository.snapshots_around(
            session, record.account_id, record.asset_id, {snapshot_id}
        )
        [entry] = await _snapshot_entries(
            session,
            around,
            shown=lambda stored: stored.snapshot.id == snapshot_id,
            imports_url=IMPORTS_URL,
        )
    return entry


async def list_snapshots(
    uow: UnitOfWork,
    owner: OwnerId,
    filters: schemas.SnapshotFilters,
    imports_url: str = IMPORTS_URL,
) -> list[SnapshotEntry]:
    def shown(stored: StoredSnapshot) -> bool:
        snapshot = stored.snapshot
        return filters.date in (None, snapshot.observed_on) and filters.purpose in (
            None,
            snapshot.purpose,
        )

    # The snapshots and the legs take two statements, which must see one state.
    async with uow.owner_transaction(owner, isolation="REPEATABLE READ") as session:
        stored = await repository.snapshots(
            session, account_id=filters.account_id, asset_id=filters.asset_id
        )
        return await _snapshot_entries(
            session, stored, shown=shown, imports_url=imports_url
        )


async def _snapshot_entries(
    session: AsyncSession,
    stored: Sequence[StoredSnapshot],
    *,
    shown: Callable[[StoredSnapshot], bool],
    imports_url: str,
) -> list[SnapshotEntry]:
    """The snapshots of ``stored`` that ``shown`` picks, by account, asset, day and
    ID, each with its evidence.

    Whether one is active, and the anchor a statement is reconciled against,
    depend on the other snapshots of its account and asset: ``stored`` holds
    all those that do. Only the statements shown are reconciled, and only their
    holdings' legs are read, as each bucket's net per day.
    """
    holdings = [
        holding
        for holding in (
            list(group)
            for _, group in groupby(stored, attrgetter("account_id", "asset_id"))
        )
        if any(map(shown, holding))
    ]
    if not holdings:
        return []
    accounts = await repository.posting_accounts(
        session, {holding[0].account_id for holding in holdings}
    )
    checkpoints = {
        (entry.account_id, entry.asset_id, entry.snapshot.observed_on)
        for holding in holdings
        for entry in _checkpoints(holding, accounts[holding[0].account_id])
        if shown(entry)
    }
    held: dict[tuple[UUID, UUID], list[AccountMovement]] = {}
    if checkpoints:
        nets = await repository.holding_nets(
            session,
            {(account, asset) for account, asset, _ in checkpoints},
            through=max(day for _, _, day in checkpoints),
        )
        held = {
            holding: list(holding_nets)
            for holding, holding_nets in groupby(
                nets, attrgetter("account_id", "asset_id")
            )
        }
    evidence = await repository.evidence_of(
        session,
        "balance_snapshot",
        {entry.snapshot.id for entry in stored if shown(entry)},
    )
    links = {
        snapshot_id: _linked(found, imports_url)
        for snapshot_id, found in evidence.items()
    }
    entries: list[SnapshotEntry] = []
    for holding in holdings:
        first = holding[0]
        entries.extend(
            _described(
                holding,
                accounts[first.account_id],
                held.get((first.account_id, first.asset_id), []),
                shown,
                links,
            )
        )
    return entries


def _checkpoints(
    holding: Sequence[StoredSnapshot], account: PostingAccount
) -> list[StoredSnapshot]:
    """One holding's active statements, if its account is in ledger mode: a
    snapshot-mode balance never comes from its legs, so nothing there is reconciled
    (docs/accounting.md#snapshot-mode)."""
    if account.tracking_mode != "ledger":
        return []
    active = {
        snapshot.id
        for snapshot in active_snapshots(entry.snapshot for entry in holding)
    }
    return [
        entry
        for entry in holding
        if entry.snapshot.id in active and entry.snapshot.purpose == "statement"
    ]


def _described(
    holding: Sequence[StoredSnapshot],
    account: PostingAccount,
    legs: Sequence[AccountMovement],
    shown: Callable[[StoredSnapshot], bool],
    links: Mapping[UUID, list[schemas.RecordEvidence]],
) -> list[SnapshotEntry]:
    """One holding's snapshots ``shown``, each active statement reconciled with its
    legs, all of them in one pass, and each with its evidence from ``links``."""
    snapshots = [entry.snapshot for entry in holding]
    active = {snapshot.id for snapshot in active_snapshots(snapshots)}
    checkpoints = [
        entry.snapshot for entry in _checkpoints(holding, account) if shown(entry)
    ]
    reconciled: dict[UUID, Reconciliation] = {}
    if checkpoints:
        anchor = select_anchor(snapshots, account.opened_on)
        reconciled = reconcile_checkpoints(checkpoints, anchor, legs)
    return [
        SnapshotEntry(
            entry.snapshot.id,
            entry.account_id,
            entry.asset_id,
            entry.snapshot.observed_on,
            entry.snapshot.quantity,
            entry.available,
            entry.blocked,
            entry.restricted,
            entry.in_transit,
            entry.snapshot.purpose,
            entry.document_date,
            entry.source,
            entry.snapshot.supersedes_id,
            entry.reason,
            entry.snapshot.id in active,
            reconciled.get(entry.snapshot.id),
            links.get(entry.snapshot.id, []),
        )
        for entry in holding
        if shown(entry)
    ]


async def _command(
    session: AsyncSession, owner: OwnerId, request: schemas.OperationRequest
) -> Command:
    match request:
        case schemas.CashInRequest() | schemas.CashOutRequest():
            return request.command(await _cash_asset(session, owner, request))
        case schemas.BuyRequest():
            currency = request.trade_currency
            fiat = await _fiat_asset(session, owner, currency, "trade_currency")
            return request.command(FiatAsset(fiat, currency))
        case schemas.SellRequest():
            return request.command(
                await _fiat_asset(session, owner, request.currency, "currency")
            )
        case _:
            return request.command()


async def _cash_asset(
    session: AsyncSession, owner: OwnerId, request: schemas.CashRequest
) -> UUID:
    """The asset sent, or the owner's fiat asset of the currency sent instead."""
    match request.asset_id, request.currency:
        case UUID() as asset_id, None:
            return asset_id
        case None, str() as currency:
            return await _fiat_asset(session, owner, currency, "currency")
        case None, None:
            raise InvalidField("asset_id", MISSING)
        case _:
            raise InvalidField("asset_id", AMBIGUOUS_ASSET)


async def _fiat_asset(
    session: AsyncSession, owner: OwnerId, currency: str, path: str
) -> UUID:
    """The owner's fiat asset of ``currency``, sent at ``path``.

    A currency the owner hasn't used yet gets its fiat asset now.
    """
    fiat = await catalog.ensure_fiat_assets(session, owner, [currency])
    if currency not in fiat:
        raise InvalidField(path, UNKNOWN_CURRENCY)
    return fiat[currency]


def _replacement(
    request: schemas.CorrectionRequest,
) -> schemas.OperationRequest | None:
    """The operation a correction states anew, or None when it voids it: one of the
    two, never both."""
    match request.replace, request.void:
        case None, None:
            raise InvalidField("replace", MISSING)
        case None, True:
            return None
        case replacement, None:
            return replacement
        case _:
            raise InvalidField("void", EXTRA_FORBIDDEN)


def _found(
    operation: repository.OperationDetail | None,
) -> repository.OperationDetail:
    if operation is None:
        raise NotFound()
    return operation


def _refusal(error: IntegrityError) -> Exception | None:
    if (
        sqlstate(error) == FOREIGN_KEY_VIOLATION
        and violated_constraint(error) in _SENT_REFERENCES
    ):
        return NotFound()
    return None

"""Ledger use cases, each in the caller's owner transaction.

A command that names another owner's account or asset breaks a composite foreign
key, as one that names a missing record does, so both are ``NotFound``.
"""

from datetime import date
from http import HTTPStatus
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.catalog import repository as catalog
from src.common.errors import (
    AMBIGUOUS_ASSET,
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
from src.ledger import idempotency, repository, schemas
from src.ledger.core.commands import Command, FiatAsset
from src.ledger.idempotency import KeyedRequest, Reply
from src.ledger.posting_handler import post_operation

# The status a posted operation is answered with. Its idempotency key keeps it.
POSTED = HTTPStatus.CREATED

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
    }
)


async def create_operation(
    uow: UnitOfWork,
    owner: OwnerId,
    request: schemas.OperationRequest,
    idempotency_key: str | None = None,
) -> Reply:
    """Post the operation, or replay the reply its key already has.

    The key, the operation and the reply commit together (ADR-0013).
    """
    keyed = None
    if idempotency_key is not None:
        body = request.model_dump(mode="json")
        keyed = KeyedRequest(
            "POST", "/operations", idempotency_key, idempotency.fingerprint(body)
        )
    async with refused_writes(_refusal), uow.owner_transaction(owner) as session:
        replayed = await idempotency.claim(session, owner, keyed)
        if replayed is not None:
            return replayed
        command = await _command(session, owner, request)
        operation_id = await post_operation(session, owner, command)
        posted = _found(await repository.find_operation(session, operation_id))
        # As FastAPI would write it: by alias, so a replay matches the documented body.
        operation = schemas.Operation.model_validate(posted).model_dump(
            mode="json", by_alias=True
        )
        reply = Reply(POSTED, operation)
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
    uow: UnitOfWork, owner: OwnerId, operation_id: UUID
) -> repository.Operation:
    async with uow.owner_transaction(owner) as session:
        return _found(await repository.find_operation(session, operation_id))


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


def _found(operation: repository.Operation | None) -> repository.Operation:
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

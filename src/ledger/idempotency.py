"""Idempotency keys, claimed inside the write transaction (ADR-0013).

See docs/accounting.md#idempotency. A key row exists only once its transaction
commits, together with the write and the reply it stored, so a refused command
leaves its key free for a retry.
"""

from dataclasses import dataclass

from pydantic import BaseModel
from sqlalchemy import ColumnElement, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.common.errors import IdempotencyKeyReused
from src.common.fingerprints import fingerprint
from src.common.ids import OwnerId, new_id
from src.ledger.tables import idempotency_keys


@dataclass(frozen=True, slots=True)
class KeyedRequest:
    """A request sent with an ``Idempotency-Key``, to ``path`` below the base path."""

    method: str
    path: str
    key: str
    fingerprint: bytes

    @property
    def resource(self) -> str:
        return f"{self.method} {self.path}"


@dataclass(frozen=True, slots=True)
class Reply:
    """A command's HTTP status and JSON body, as it was first sent or as replayed."""

    status_code: int
    body: dict[str, object]
    replayed: bool = False


def keyed_post(
    path: str, idempotency_key: str | None, request: BaseModel
) -> KeyedRequest | None:
    """The request ``POST`` to ``path`` under its key, fingerprinted as validated."""
    if idempotency_key is None:
        return None
    body = request.model_dump(mode="json")
    return KeyedRequest("POST", path, idempotency_key, fingerprint(body))


async def claim(
    session: AsyncSession, owner: OwnerId, request: KeyedRequest | None
) -> Reply | None:
    """Claim the key for this transaction, or return the reply stored under it.

    ``None`` means the command is this transaction's to run. While another
    transaction holds the key uncommitted, the insert waits on the unique index
    until it ends. Under READ COMMITTED the read that follows sees what it
    committed: its reply, or no row if it rolled back.
    """
    if request is None:
        return None
    claimed = await session.scalar(
        insert(idempotency_keys)
        .values(
            owner_id=owner,
            id=new_id(),
            method=request.method,
            resource=request.resource,
            key=request.key,
            fingerprint=request.fingerprint,
        )
        .on_conflict_do_nothing(
            index_elements=["owner_id", "method", "resource", "key"]
        )
        .returning(idempotency_keys.c.id)
    )
    if claimed is not None:
        return None
    stored = (
        await session.execute(
            select(
                idempotency_keys.c.fingerprint,
                idempotency_keys.c.status_code,
                idempotency_keys.c.response,
            ).where(*_keyed(owner, request))
        )
    ).one()
    if stored.fingerprint != request.fingerprint:
        raise IdempotencyKeyReused()
    return Reply(stored.status_code, stored.response, replayed=True)


async def record(
    session: AsyncSession, owner: OwnerId, request: KeyedRequest | None, reply: Reply
) -> None:
    """Store the reply under the key this transaction claimed."""
    if request is None:
        return
    await session.execute(
        update(idempotency_keys)
        .where(*_keyed(owner, request))
        .values(status_code=reply.status_code, response=reply.body)
    )


def _keyed(owner: OwnerId, request: KeyedRequest) -> tuple[ColumnElement[bool], ...]:
    return (
        idempotency_keys.c.owner_id == owner,
        idempotency_keys.c.method == request.method,
        idempotency_keys.c.resource == request.resource,
        idempotency_keys.c.key == request.key,
    )

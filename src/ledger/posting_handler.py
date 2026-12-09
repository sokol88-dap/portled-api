"""The one posting path, shared by manual entry and import commit.

It writes in its caller's transaction and never commits, so an import commit can
post many operations at once (docs/architecture.md#the-shared-posting-path).
"""

from typing import Any
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession

from src.common.ids import OwnerId, new_id
from src.ledger import repository
from src.ledger.core.commands import Command
from src.ledger.core.posting import plan_operation, refuse_before_opening

_COMMANDS: TypeAdapter[Command] = TypeAdapter(Command)


async def post_operation(
    session: AsyncSession, owner: OwnerId, command: Command
) -> UUID:
    """Post ``command`` as a new operation, and return the operation's ID.

    The plan and its checks come first, so a command they refuse writes nothing.
    """
    plan = plan_operation(command)
    refuse_before_opening(plan, await repository.opening_days(session, plan.accounts))
    operation_id, revision_id = new_id(), new_id()
    await repository.insert_operation(
        session,
        owner,
        operation_id=operation_id,
        revision_id=revision_id,
        operation_type=command.operation_type,
        occurred_on=plan.occurred_on,
        payload=_payload(command),
    )
    await repository.insert_movements(
        session, owner, operation_id, revision_id, plan.movements
    )
    return operation_id


def _payload(command: Command) -> dict[str, Any]:
    """The facts the revision keeps: the command as JSON, decimals as strings."""
    payload: dict[str, Any] = _COMMANDS.dump_python(command, mode="json")
    return payload

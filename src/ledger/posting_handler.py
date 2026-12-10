"""The one posting path, shared by manual entry and import commit.

It writes in its caller's transaction and never commits, so an import commit can
post many operations at once (docs/architecture.md#the-shared-posting-path).
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession

from src.common.ids import OwnerId, new_id
from src.ledger import repository
from src.ledger.core.balances import select_anchor
from src.ledger.core.commands import Command
from src.ledger.core.invariants import Holding, is_checked, refuse_shortfall
from src.ledger.core.posting import PostingPlan, plan_operation, refuse_before_opening
from src.ledger.locking import lock_for_posting
from src.ledger.repository import PostingAccount

_COMMANDS: TypeAdapter[Command] = TypeAdapter(Command)


async def post_operation(
    session: AsyncSession, owner: OwnerId, command: Command
) -> UUID:
    """Post ``command`` as a new operation, and return the operation's ID.

    The plan and its checks come first, so a command they refuse writes nothing.
    The invariants are checked after the writes, against what the transaction now
    holds (docs/accounting.md#invariants).
    """
    plan = plan_operation(command)
    await lock_for_posting(session, plan.accounts)
    accounts = await repository.posting_accounts(session, plan.accounts)
    refuse_before_opening(
        plan,
        {
            account_id: account.opened_on
            for account_id, account in accounts.items()
            if account.opened_on is not None
        },
    )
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
    await _refuse_shortfall(session, plan, accounts)
    return operation_id


async def _refuse_shortfall(
    session: AsyncSession, plan: PostingPlan, accounts: Mapping[UUID, PostingAccount]
) -> None:
    """Check each holding the plan has a leg at, unless it may go below zero.

    The legs are written, so every account is the owner's: another owner's would
    have broken a foreign key.
    """
    held = {
        (leg.holder, leg.asset_id) for leg in plan.movements if leg.holder != "transit"
    }
    fiat: set[UUID] = set()
    if any(accounts[account_id].allow_negative for account_id, _ in held):
        fiat = await repository.fiat_assets(session, {asset_id for _, asset_id in held})
    holdings: list[Holding] = []
    for account_id, asset_id in held:
        account = accounts[account_id]
        if not is_checked(
            account.tracking_mode, account.allow_negative, asset_id in fiat
        ):
            continue
        # No opening balance is recorded yet, so the opening day anchors it.
        anchor = select_anchor((), account.opened_on)
        legs = await repository.daily_nets(
            session,
            account_id,
            asset_id,
            anchor_on=None if anchor is None else anchor.on,
            since=plan.occurred_on,
        )
        holdings.append(Holding(account_id, asset_id, anchor, tuple(legs)))
    refuse_shortfall(holdings, plan.movements)


def _payload(command: Command) -> dict[str, Any]:
    """The facts the revision keeps: the command as JSON, decimals as strings."""
    payload: dict[str, Any] = _COMMANDS.dump_python(command, mode="json")
    return payload

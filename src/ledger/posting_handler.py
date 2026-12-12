"""The one posting path, shared by manual entry and import commit.

It writes in its caller's transaction and never commits, so an import commit can
post many operations at once (docs/architecture.md#the-shared-posting-path).
"""

from collections.abc import Collection, Mapping
from datetime import date
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession

from src.common.ids import OwnerId, new_id
from src.ledger import repository
from src.ledger.core.balances import select_anchor
from src.ledger.core.commands import Command
from src.ledger.core.invariants import (
    Holding,
    LotAllocationConflict,
    LotNotAvailable,
    checked_buckets,
    lot_overdrafts,
    refuse_shortfall,
    unsettled_inferences,
)
from src.ledger.core.lots import HeldLeg, measures_holdings
from src.ledger.core.movements import BETWEEN_BUCKETS
from src.ledger.core.posting import (
    PostingPlan,
    attribute_draws,
    name_new_lots,
    plan_operation,
    refuse_before_opening,
    refuse_fiat_trade,
)
from src.ledger.locking import lock_for_posting
from src.ledger.repository import PostingAccount

_COMMANDS: TypeAdapter[Command] = TypeAdapter(Command)


async def post_operation(
    session: AsyncSession, owner: OwnerId, command: Command
) -> UUID:
    """Post ``command`` as a new operation, and return the operation's ID.

    The plan and its checks come first, so a command they refuse writes nothing.
    The lots its units come from are read under the accounts' locks. The
    invariants are checked after the writes, against what the transaction now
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
    # Cash is in no lot: a trade of it is refused, and a draw of it names none.
    fiat = await repository.fiat_assets(
        session, {leg.asset_id for leg in plan.movements}
    )
    refuse_fiat_trade(plan, fiat)
    plan, opened = name_new_lots(plan, iter(new_id, None))
    plan = await _attribute(session, plan, fiat, accounts)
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
    if opened:
        await repository.insert_lots(session, owner, operation_id, opened)
    await repository.insert_movements(
        session, owner, operation_id, revision_id, plan.movements
    )
    await _refuse_shortfall(session, plan, accounts, fiat)
    await _refuse_lot_conflicts(session, plan, fiat, operation_id)
    return operation_id


async def _attribute(
    session: AsyncSession,
    plan: PostingPlan,
    fiat: Collection[UUID],
    accounts: Mapping[UUID, PostingAccount],
) -> PostingPlan:
    """Name the lots each of the plan's draws comes from, from those at its source.

    Each source is read once, up to its latest draw. A draw that names its lots,
    or one from a snapshot-mode account, whose legs never say what it holds, reads
    none.
    """
    unmeasured = {
        account_id
        for account_id, account in accounts.items()
        if not measures_holdings(account.tracking_mode)
    }
    draws = [draw for draw in plan.draws if draw.asset_id not in fiat]
    read_through: dict[tuple[UUID, UUID], date] = {}
    for draw in draws:
        if not draw.lots and draw.account_id not in unmeasured:
            source = draw.account_id, draw.asset_id
            read_through[source] = max(draw.on, read_through.get(source, draw.on))
    history: dict[tuple[UUID, UUID], list[HeldLeg[UUID]]] = {}
    for (account_id, asset_id), through in sorted(read_through.items()):
        history[account_id, asset_id] = await repository.lot_legs(
            session, asset_id, account_id, through=through
        )
    return attribute_draws(
        plan,
        {draw: history.get((draw.account_id, draw.asset_id), []) for draw in draws},
        unmeasured,
    )


async def _refuse_lot_conflicts(
    session: AsyncSession,
    plan: PostingPlan,
    fiat: Collection[UUID],
    operation_id: UUID,
) -> None:
    """Refuse a posting that leaves a lot at an account unable to cover a draw, or
    a later draw's single candidate no longer the only lot it could be.

    Checked after the writes, from the posting's earliest leg at each account and
    asset. A transit holder's portion comes only from its own transfer, which never
    delivers more than it sent.
    """
    since: dict[tuple[UUID, UUID], date] = {}
    for leg in plan.movements:
        # A move between buckets changes no lot's bound and no single candidate.
        if (
            leg.holder == "transit"
            or leg.asset_id in fiat
            or leg.role in BETWEEN_BUCKETS
        ):
            continue
        holding = leg.holder, leg.asset_id
        since[holding] = min(leg.effective_on, since.get(holding, leg.effective_on))
    dependent: dict[UUID, None] = {}
    for (account_id, asset_id), checked_from in sorted(since.items()):
        legs = await repository.lot_legs(
            session, asset_id, account_id, through=date.max
        )
        for overdraft in lot_overdrafts(legs, checked_from):
            if operation_id in overdraft.operation_ids:
                raise LotNotAvailable
            dependent.update(dict.fromkeys(overdraft.operation_ids))
        dependent.update(
            dict.fromkeys(unsettled_inferences(legs, checked_from, operation_id))
        )
    if dependent:
        raise LotAllocationConflict(tuple(dependent))


async def _refuse_shortfall(
    session: AsyncSession,
    plan: PostingPlan,
    accounts: Mapping[UUID, PostingAccount],
    fiat: Collection[UUID],
) -> None:
    """Check the buckets of each holding the plan has a leg at that may not go below
    zero.

    The legs are written, so every account is the owner's: another owner's would
    have broken a foreign key. ``fiat`` holds the plan's assets that are fiat.
    """
    held = {
        (leg.holder, leg.asset_id) for leg in plan.movements if leg.holder != "transit"
    }
    holdings: list[Holding] = []
    for account_id, asset_id in held:
        account = accounts[account_id]
        checked = checked_buckets(
            account.tracking_mode, account.allow_negative, asset_id in fiat
        )
        if not checked:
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
        holdings.append(Holding(account_id, asset_id, anchor, tuple(legs), checked))
    refuse_shortfall(holdings, plan.movements)


def _payload(command: Command) -> dict[str, Any]:
    """The facts the revision keeps: the command as JSON, decimals as strings."""
    payload: dict[str, Any] = _COMMANDS.dump_python(command, mode="json")
    return payload

"""The one posting path, shared by manual entry and import commit, for operations
and for balance snapshots.

It writes in its caller's transaction and never commits, so an import commit can
post many operations at once (docs/architecture.md#the-shared-posting-path).
"""

from collections.abc import Collection, Mapping, Sequence
from datetime import date
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession

from src.common.errors import NotFound
from src.common.ids import OwnerId, new_id
from src.ledger import repository
from src.ledger.core.balances import (
    Anchor,
    DatedQuantity,
    Demotion,
    admit_snapshot,
    refuse_transit_opening,
    select_anchor,
)
from src.ledger.core.commands import Command, RecordSnapshot
from src.ledger.core.invariants import (
    Holding,
    LotAllocationConflict,
    LotNotAvailable,
    anchor_lot_conflicts,
    checked_buckets,
    lot_overdrafts,
    refuse_anchor_shortfall,
    refuse_shortfall,
    unsettled_inferences,
)
from src.ledger.core.lots import HeldLeg, anchor_leg, measures_holdings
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
from src.ledger.repository import PostingAccount, StoredSnapshot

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
    anchors = await _anchors(session, plan, accounts)
    plan = await _attribute(session, plan, fiat, accounts, anchors)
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
    await _refuse_shortfall(session, plan, accounts, fiat, anchors)
    await _refuse_lot_conflicts(session, plan, fiat, anchors, operation_id)
    return operation_id


async def record_snapshot(
    session: AsyncSession, owner: OwnerId, record: RecordSnapshot
) -> UUID:
    """Record an observation of an account's asset, and return its ID.

    The account is locked as a posting locks it, so the writers of its snapshots
    and of its legs take turns: each one reads what the one before committed, so
    at most one opening of each asset is ever active. A snapshot that moves the
    anchor is refused if it leaves a day short that wasn't, or breaks a lot draw
    from the earlier anchor's day on (docs/accounting.md#recording-snapshots).
    """
    await lock_for_posting(session, [record.account_id])
    account = (await repository.posting_accounts(session, [record.account_id])).get(
        record.account_id
    )
    if account is None:
        raise NotFound
    refuse_transit_opening(record, tracking_mode=account.tracking_mode)
    named = () if record.supersedes_id is None else (record.supersedes_id,)
    stored = await repository.snapshots_around(
        session, record.account_id, record.asset_id, named
    )
    before = [entry.snapshot for entry in stored]
    demotion = admit_snapshot(before, record, opened_on=account.opened_on)
    snapshot_id = new_id()
    await repository.insert_snapshot(session, owner, snapshot_id, record)
    if demotion is not None:
        displaced = next(
            entry for entry in stored if entry.snapshot.id == demotion.supersedes_id
        )
        # The checkpoint is no new observation: it ranks as the opening did.
        await repository.insert_snapshot(
            session,
            owner,
            new_id(),
            _demoted(displaced, demotion),
            recorded_at=displaced.snapshot.recorded_at,
        )
    previous = select_anchor(before, account.opened_on)
    anchor = await _anchor(session, record.account_id, record.asset_id, account)
    if anchor != previous:
        await _refuse_moved_anchor(session, record, account, anchor, previous)
    return snapshot_id


def _demoted(displaced: StoredSnapshot, demotion: Demotion) -> RecordSnapshot:
    """The statement that repeats the displaced opening in full, and supersedes it."""
    opening = displaced.snapshot
    return RecordSnapshot(
        displaced.account_id,
        displaced.asset_id,
        opening.observed_on,
        opening.quantity,
        "statement",
        displaced.source,
        available=displaced.available,
        blocked=displaced.blocked,
        restricted=displaced.restricted,
        in_transit=displaced.in_transit,
        document_date=displaced.document_date,
        supersedes_id=demotion.supersedes_id,
        reason=demotion.reason,
    )


async def _refuse_moved_anchor(
    session: AsyncSession,
    record: RecordSnapshot,
    account: PostingAccount,
    anchor: Anchor | None,
    previous: Anchor | None,
) -> None:
    """Refuse an anchor that leaves the holding short at the end of a day, or breaks
    a lot draw there: it changes every balance after it, and what its lots may hold.

    Cash is in no lot, and a snapshot-mode account's legs never say what it holds,
    so neither has its lots checked again.
    """
    fiat = bool(await repository.fiat_assets(session, [record.asset_id]))
    checked = checked_buckets(account.tracking_mode, account.allow_negative, fiat)
    if checked:
        nets = await repository.daily_nets(
            session,
            record.account_id,
            record.asset_id,
            anchor_on=None if anchor is None else anchor.on,
            since=date.min,
        )
        refuse_anchor_shortfall(
            Holding(record.account_id, record.asset_id, anchor, tuple(nets), checked),
            previous,
        )
    if fiat or not measures_holdings(account.tracking_mode):
        return
    legs = await repository.lot_legs(
        session, record.asset_id, record.account_id, through=date.max
    )
    conflicts = anchor_lot_conflicts(record.account_id, legs, anchor, previous)
    if conflicts:
        raise LotAllocationConflict(conflicts)


async def _anchor(
    session: AsyncSession, account_id: UUID, asset_id: UUID, account: PostingAccount
) -> Anchor | None:
    """The anchor of the account's asset: its active opening, or its opening day."""
    openings = await repository.active_openings(session, account_id, asset_id)
    return select_anchor(openings, account.opened_on)


async def _anchors(
    session: AsyncSession, plan: PostingPlan, accounts: Mapping[UUID, PostingAccount]
) -> dict[tuple[UUID, UUID], Anchor | None]:
    """The anchor of each holding the plan has a leg at, read once: a posting never
    moves one, and the accounts' locks keep every other writer out.

    Only accounts whose legs say what they hold have one here. Another owner's
    account isn't among ``accounts``: its foreign key refuses the posting later.
    """
    held = {
        (leg.holder, leg.asset_id) for leg in plan.movements if leg.holder != "transit"
    }
    anchors: dict[tuple[UUID, UUID], Anchor | None] = {}
    for account_id, asset_id in sorted(held):
        account = accounts.get(account_id)
        if account is not None and measures_holdings(account.tracking_mode):
            anchors[account_id, asset_id] = await _anchor(
                session, account_id, asset_id, account
            )
    return anchors


async def _attribute(
    session: AsyncSession,
    plan: PostingPlan,
    fiat: Collection[UUID],
    accounts: Mapping[UUID, PostingAccount],
    anchors: Mapping[tuple[UUID, UUID], Anchor | None],
) -> PostingPlan:
    """Name the lots each of the plan's draws comes from, from those at its source.

    Each source is read once, up to its latest draw. A draw that names its lots,
    or one from a snapshot-mode account, whose legs never say what it holds, reads
    none. Nor does one from another owner's account, which holds nothing the owner
    can see: its foreign key refuses the posting later.
    """
    unmeasured = {
        account_id
        for account_id, account in accounts.items()
        if not measures_holdings(account.tracking_mode)
    }
    draws = [draw for draw in plan.draws if draw.asset_id not in fiat]
    read_through: dict[tuple[UUID, UUID], date] = {}
    for draw in draws:
        if (
            not draw.lots
            and draw.account_id in accounts
            and draw.account_id not in unmeasured
        ):
            source = draw.account_id, draw.asset_id
            read_through[source] = max(draw.on, read_through.get(source, draw.on))
    history: dict[tuple[UUID, UUID], list[HeldLeg[UUID]]] = {}
    unknown: dict[tuple[UUID, UUID], date | None] = {}
    for (account_id, asset_id), through in sorted(read_through.items()):
        anchor = anchors.get((account_id, asset_id))
        planned = [
            leg
            for leg in plan.movements
            if leg.holder == account_id and leg.asset_id == asset_id
        ]
        history[account_id, asset_id] = await _lot_history(
            session, account_id, asset_id, anchor, through=through, planned=planned
        )
        unknown[account_id, asset_id] = await _unknown_through(
            session, account_id, asset_id, anchor, planned=planned
        )
    uncertain = {
        draw
        for draw in draws
        if (until := unknown.get((draw.account_id, draw.asset_id))) is not None
        and draw.on <= until
    }
    return attribute_draws(
        plan,
        {draw: history.get((draw.account_id, draw.asset_id), []) for draw in draws},
        unmeasured,
        uncertain,
    )


async def _lot_history(
    session: AsyncSession,
    account_id: UUID,
    asset_id: UUID,
    anchor: Anchor | None,
    *,
    through: date,
    planned: Sequence[DatedQuantity],
) -> list[HeldLeg[UUID]]:
    """The asset's legs at the account up to the end of ``through``, led by what its
    ``anchor`` holds that they don't say, with the ``planned`` legs not yet written
    counted too. A snapshot-mode account's legs never say what it holds, so it is
    given no anchor here."""
    legs = await repository.lot_legs(session, asset_id, account_id, through=through)
    opened = anchor_leg(account_id, [*legs, *planned], anchor, through=through)
    return legs if opened is None else [opened, *legs]


async def _unknown_through(
    session: AsyncSession,
    account_id: UUID,
    asset_id: UUID,
    anchor: Anchor | None,
    *,
    planned: Sequence[DatedQuantity],
) -> date | None:
    """The day through which the holding's history is incomplete: its opening's,
    when the opening holds units its legs up to then, the ``planned`` ones
    included, don't say. Those units may have been there any day before it."""
    if anchor is None or anchor.on is None:
        return None
    held = await repository.held_through(session, asset_id, {account_id: anchor.on})
    opened = anchor_leg(
        account_id, [held[account_id], *planned], anchor, through=date.max
    )
    return None if opened is None else opened.effective_on


async def _refuse_lot_conflicts(
    session: AsyncSession,
    plan: PostingPlan,
    fiat: Collection[UUID],
    anchors: Mapping[tuple[UUID, UUID], Anchor | None],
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
        # The posting's legs are written, so they are among those read.
        legs = await _lot_history(
            session,
            account_id,
            asset_id,
            anchors.get((account_id, asset_id)),
            through=date.max,
            planned=(),
        )
        for overdraft in lot_overdrafts(legs, checked_from):
            if operation_id in overdraft.operation_ids:
                raise LotNotAvailable
            dependent.update(dict.fromkeys(overdraft.operation_ids))
        unknown = await _unknown_through(
            session,
            account_id,
            asset_id,
            anchors.get((account_id, asset_id)),
            planned=(),
        )
        dependent.update(
            dict.fromkeys(
                unsettled_inferences(legs, checked_from, operation_id, unknown)
            )
        )
    if dependent:
        raise LotAllocationConflict(tuple(dependent))


async def _refuse_shortfall(
    session: AsyncSession,
    plan: PostingPlan,
    accounts: Mapping[UUID, PostingAccount],
    fiat: Collection[UUID],
    anchors: Mapping[tuple[UUID, UUID], Anchor | None],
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
        anchor = anchors[account_id, asset_id]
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

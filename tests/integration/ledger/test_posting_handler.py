"""The shared posting path writes in its caller's transaction and never commits."""

from collections.abc import Sized
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

import pytest
from sqlalchemy import event, func, insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from src.catalog.repository import ensure_fiat_assets
from src.catalog.tables import accounts, assets
from src.common.errors import InvalidFields
from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork
from src.ledger import repository
from src.ledger.core.commands import (
    Buy,
    CashIn,
    CashOut,
    FiatAsset,
    ItemisedFee,
    LotPortion,
    RecordSnapshot,
    Restrict,
    Transfer,
)
from src.ledger.core.corrections import Correction
from src.ledger.core.invariants import (
    DailyNet,
    InsufficientQuantity,
    LotAllocationConflict,
)
from src.ledger.core.lots import HeldThrough
from src.ledger.core.posting import plan_operation
from src.ledger.locking import lock_for_posting, lock_operations
from src.ledger.posting_handler import (
    DeferredChecks,
    correct_operation,
    post_operation,
    record_snapshot,
    refuse_deferred,
)
from src.ledger.tables import balance_snapshots, operation_revisions, operations

if TYPE_CHECKING:
    from conftest import MakeUser

SENT_ON = date(2026, 11, 3)


class Abandoned(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Wallets:
    owner: OwnerId
    wallet_a: UUID = field(default_factory=new_id)
    wallet_b: UUID = field(default_factory=new_id)
    coin: UUID = field(default_factory=new_id)

    def funding(self) -> CashIn:
        return CashIn(self.wallet_a, self.coin, Decimal(1), SENT_ON)

    def transfer(self, received_on: date = SENT_ON) -> Transfer:
        return Transfer(
            self.wallet_a,
            self.wallet_b,
            self.coin,
            Decimal("0.400"),
            SENT_ON,
            received_on,
            fees=(ItemisedFee(self.wallet_a, self.coin, Decimal("0.005")),),
        )


@pytest.fixture
async def alice(api_uow: UnitOfWork, make_user: MakeUser) -> Wallets:
    wallets = Wallets(await make_user("alice"))
    async with api_uow.owner_transaction(wallets.owner) as session:
        await session.execute(
            insert(accounts),
            [
                {
                    "owner_id": wallets.owner,
                    "id": account,
                    "kind": "wallet",
                    "label": label,
                    "tracking_mode": "ledger",
                }
                for account, label in (
                    (wallets.wallet_a, "Wallet A"),
                    (wallets.wallet_b, "Wallet B"),
                )
            ],
        )
        await session.execute(
            insert(assets).values(
                owner_id=wallets.owner,
                id=wallets.coin,
                asset_class="crypto",
                name="Coin C",
            )
        )
    return wallets


async def test_operations_posted_in_one_transaction_commit_together(
    api_uow: UnitOfWork, alice: Wallets
) -> None:
    async with api_uow.owner_transaction(alice.owner) as session:
        funded = await post_operation(session, alice.owner, alice.funding())
        sent = await post_operation(session, alice.owner, alice.transfer())

    async with api_uow.owner_transaction(alice.owner) as session:
        found = [
            await repository.find_operation(session, id_) for id_ in (funded, sent)
        ]

    assert [operation.type if operation else None for operation in found] == [
        "cash_in",
        "transfer",
    ]


async def test_a_rollback_undoes_every_operation_the_handler_posted(
    api_uow: UnitOfWork, alice: Wallets
) -> None:
    posted: list[UUID] = []

    with pytest.raises(Abandoned):
        async with api_uow.owner_transaction(alice.owner) as session:
            posted.append(await post_operation(session, alice.owner, alice.funding()))
            posted.append(await post_operation(session, alice.owner, alice.transfer()))
            raise Abandoned

    async with api_uow.owner_transaction(alice.owner) as session:
        found = [await repository.find_operation(session, id_) for id_ in posted]
    assert found == [None, None]


async def test_the_first_revision_keeps_the_command_as_its_payload(
    api_uow: UnitOfWork, alice: Wallets
) -> None:
    async with api_uow.owner_transaction(alice.owner) as session:
        await post_operation(session, alice.owner, alice.funding())
        sent = await post_operation(session, alice.owner, alice.transfer())

    async with api_uow.owner_transaction(alice.owner) as session:
        revision = (
            await session.execute(
                select(
                    operation_revisions.c.revision,
                    operation_revisions.c.kind,
                    operation_revisions.c.type,
                    operation_revisions.c.payload,
                ).where(operation_revisions.c.operation_id == sent)
            )
        ).one()

    assert tuple(revision) == (
        1,
        "original",
        "transfer",
        {
            "from_account_id": str(alice.wallet_a),
            "to_account_id": str(alice.wallet_b),
            "asset_id": str(alice.coin),
            "quantity": "0.400",
            "sent_on": "2026-11-03",
            "received_on": "2026-11-03",
            "lots": [],
            "fees": [
                {
                    "account_id": str(alice.wallet_a),
                    "asset_id": str(alice.coin),
                    "quantity": "0.005",
                    "booked_on": None,
                    "lots": [],
                }
            ],
        },
    )


async def test_a_restriction_keeps_its_evidence_in_its_revision(
    api_uow: UnitOfWork, alice: Wallets
) -> None:
    evidence = "Wallet statement of 3 November: pledged"
    restriction = Restrict(alice.wallet_a, alice.coin, Decimal(1), SENT_ON, evidence)
    async with api_uow.owner_transaction(alice.owner) as session:
        await post_operation(session, alice.owner, alice.funding())
        restricted = await post_operation(session, alice.owner, restriction)

    async with api_uow.owner_transaction(alice.owner) as session:
        payload = await session.scalar(
            select(operation_revisions.c.payload).where(
                operation_revisions.c.operation_id == restricted
            )
        )

    assert payload == {
        "account_id": str(alice.wallet_a),
        "asset_id": str(alice.coin),
        "quantity": "1",
        "on": "2026-11-03",
        "evidence": evidence,
    }


async def test_a_refused_command_writes_nothing(
    api_uow: UnitOfWork, alice: Wallets
) -> None:
    """Planned before any write, so a caller's transaction can go on without it."""
    async with api_uow.owner_transaction(alice.owner) as session:
        with pytest.raises(InvalidFields):
            await post_operation(
                session, alice.owner, alice.transfer(received_on=date(2026, 11, 2))
            )
        written = await session.scalar(select(func.count()).select_from(operations))

    assert written == 0


async def test_a_holdings_legs_are_read_as_daily_nets_with_its_history_folded(
    api_uow: UnitOfWork, alice: Wallets
) -> None:
    """Legs on or before the anchor's day fold into it, the rest before ``since``
    into the day before it, and each day from ``since`` on stays its own."""
    booked = [
        (date(2026, 11, day), quantity)
        for day, quantity in [(1, 1), (2, 2), (4, 4), (5, 8), (6, 16), (6, 32)]
    ]
    async with api_uow.owner_transaction(alice.owner) as session:
        for on, quantity in booked:
            await post_operation(
                session,
                alice.owner,
                CashIn(alice.wallet_a, alice.coin, Decimal(quantity), on),
            )

    async with api_uow.owner_transaction(alice.owner) as session:
        nets = await repository.daily_nets(
            session,
            alice.wallet_a,
            alice.coin,
            anchor_on=date(2026, 11, 2),
            since=date(2026, 11, 6),
        )

    assert nets == [
        DailyNet("available", date(2026, 11, 2), Decimal(3)),
        DailyNet("available", date(2026, 11, 5), Decimal(12)),
        DailyNet("available", date(2026, 11, 6), Decimal(48)),
    ]


async def test_only_the_holdings_asked_for_are_read_for_their_checkpoints(
    api_uow: UnitOfWork, alice: Wallets
) -> None:
    """Each bucket's net per day, up to the day asked: Wallet A's legs and those
    after 3 November are left out."""
    async with api_uow.owner_transaction(alice.owner) as session:
        await post_operation(session, alice.owner, alice.funding())
        await post_operation(session, alice.owner, alice.transfer())
        await post_operation(
            session,
            alice.owner,
            Transfer(
                alice.wallet_a,
                alice.wallet_b,
                alice.coin,
                Decimal("0.1"),
                date(2026, 11, 4),
                date(2026, 11, 4),
            ),
        )

    async with api_uow.owner_transaction(alice.owner) as session:
        nets = await repository.holding_nets(
            session, {(alice.wallet_b, alice.coin)}, through=SENT_ON
        )

    assert nets == [
        repository.AccountMovement(
            alice.wallet_b, alice.coin, "available", SENT_ON, Decimal("0.400")
        )
    ]


async def test_any_number_of_holdings_is_read_with_the_same_parameters(
    api_engine: AsyncEngine, api_uow: UnitOfWork, alice: Wallets
) -> None:
    """The pairs go as two arrays, so even more holdings than a statement can take
    parameters for are read in one statement."""
    sent: list[int] = []

    def count(*args: object) -> None:
        parameters = args[3]
        if isinstance(parameters, Sized):
            sent.append(len(parameters))

    pairs = {(new_id(), new_id()) for _ in range(200)}
    event.listen(api_engine.sync_engine, "before_cursor_execute", count)
    try:
        async with api_uow.owner_transaction(alice.owner) as session:
            await repository.holding_nets(session, pairs, through=SENT_ON)
    finally:
        event.remove(api_engine.sync_engine, "before_cursor_execute", count)

    # The owner context is set first, with its own two parameters.
    assert sent[1:] == [3]


async def test_what_accounts_legs_bring_through_their_days_is_summed_at_once(
    api_uow: UnitOfWork, alice: Wallets
) -> None:
    """Wallet A's credit of 1, less the 0.400 sent and the 0.005 fee, through
    3 November; Wallet B's 0.400 through 2 November is nothing yet. Neither counts
    what came after."""
    async with api_uow.owner_transaction(alice.owner) as session:
        await post_operation(session, alice.owner, alice.funding())
        await post_operation(session, alice.owner, alice.transfer())
        await post_operation(
            session,
            alice.owner,
            CashIn(alice.wallet_a, alice.coin, Decimal(5), date(2026, 11, 4)),
        )

    async with api_uow.owner_transaction(alice.owner) as session:
        held = await repository.held_through(
            session,
            alice.coin,
            {alice.wallet_a: SENT_ON, alice.wallet_b: date(2026, 11, 2)},
        )

    assert held == {
        alice.wallet_a: HeldThrough(SENT_ON, Decimal("0.595")),
        alice.wallet_b: HeldThrough(date(2026, 11, 2), Decimal(0)),
    }


async def test_a_posting_reads_each_holdings_opening_once(
    api_engine: AsyncEngine, api_uow: UnitOfWork, alice: Wallets
) -> None:
    """A posting never moves an anchor, so the transfer's two holdings each read
    theirs once, for attribution and every check after the writes alike."""
    async with api_uow.owner_transaction(alice.owner) as session:
        await post_operation(session, alice.owner, alice.funding())
    reads: list[str] = []

    def record(*args: object) -> None:
        statement = args[2]
        if isinstance(statement, str) and "portled.balance_snapshots" in statement:
            reads.append(statement)

    event.listen(api_engine.sync_engine, "before_cursor_execute", record)
    try:
        async with api_uow.owner_transaction(alice.owner) as session:
            await post_operation(session, alice.owner, alice.transfer())
    finally:
        event.remove(api_engine.sync_engine, "before_cursor_execute", record)

    assert len(reads) == 2
    assert all("superseding" in read for read in reads)


async def test_only_an_active_opening_is_read_as_the_anchor(
    api_uow: UnitOfWork, alice: Wallets
) -> None:
    """Superseded openings and statements are left out."""
    opening, corrected = new_id(), new_id()
    # A multi-row insert takes its columns from the first row, so all name them.
    row = {
        "owner_id": alice.owner,
        "account_id": alice.wallet_a,
        "asset_id": alice.coin,
        "observed_on": SENT_ON,
        "source": "Wallet export",
        "supersedes_id": None,
        "reason": None,
    }
    async with api_uow.owner_transaction(alice.owner) as session:
        await session.execute(
            insert(balance_snapshots),
            [
                {**row, "id": opening, "quantity": Decimal(1), "purpose": "opening"},
                {
                    **row,
                    "id": corrected,
                    "quantity": Decimal(2),
                    "purpose": "opening",
                    "supersedes_id": opening,
                    "reason": "Misread",
                },
                {**row, "id": new_id(), "quantity": Decimal(3), "purpose": "statement"},
            ],
        )

    async with api_uow.owner_transaction(alice.owner) as session:
        openings = await repository.active_openings(session, alice.wallet_a, alice.coin)

    assert [(found.id, found.quantity) for found in openings] == [
        (corrected, Decimal(2))
    ]


async def test_a_snapshot_is_checked_against_the_rows_it_needs_alone(
    api_uow: UnitOfWork, alice: Wallets
) -> None:
    """The active opening, the statement named, and its correction: not the old
    opening the active one corrects, nor an unrelated statement."""
    old, opening, named, correction, other = (new_id() for _ in range(5))
    # A multi-row insert takes its columns from the first row, so all name them.
    row = {
        "owner_id": alice.owner,
        "account_id": alice.wallet_a,
        "asset_id": alice.coin,
        "observed_on": SENT_ON,
        "quantity": Decimal(1),
        "source": "Wallet export",
        "supersedes_id": None,
        "reason": None,
    }
    async with api_uow.owner_transaction(alice.owner) as session:
        await session.execute(
            insert(balance_snapshots),
            [
                {**row, "id": old, "purpose": "opening"},
                {
                    **row,
                    "id": opening,
                    "purpose": "opening",
                    "supersedes_id": old,
                    "reason": "Misread",
                },
                {**row, "id": named, "purpose": "statement"},
                {
                    **row,
                    "id": correction,
                    "purpose": "statement",
                    "supersedes_id": named,
                    "reason": "Misread",
                },
                {**row, "id": other, "purpose": "statement"},
            ],
        )

    async with api_uow.owner_transaction(alice.owner) as session:
        around = await repository.snapshots_around(
            session, alice.wallet_a, alice.coin, {named}
        )

    assert {entry.snapshot.id for entry in around} == {opening, named, correction}


async def test_legs_carrying_a_lot_not_yet_named_are_never_written(
    api_uow: UnitOfWork, alice: Wallets
) -> None:
    """``name_new_lots`` gives a buy's lot its ID before its legs are written."""
    buy = Buy(
        custody_account_id=alice.wallet_a,
        asset_id=alice.coin,
        units=Decimal(1),
        cash_account_id=alice.wallet_a,
        trade_currency=FiatAsset(new_id(), "USD"),
        trade_amount=Decimal(10),
        trade_on=SENT_ON,
    )

    with pytest.raises(TypeError, match="named"):
        async with api_uow.owner_transaction(alice.owner) as session:
            await repository.insert_movements(
                session, alice.owner, new_id(), new_id(), plan_operation(buy).movements
            )


async def test_a_restriction_at_the_source_leaves_its_only_lot_the_candidate(
    api_uow: UnitOfWork, alice: Wallets
) -> None:
    """A move between buckets takes no units out, so they stay the lot's."""
    async with api_uow.owner_transaction(alice.owner) as session:
        usd = (await ensure_fiat_assets(session, alice.owner, ["USD"]))["USD"]
        for command in (
            CashIn(alice.wallet_a, usd, Decimal(100), SENT_ON),
            Buy(
                alice.wallet_a,
                alice.coin,
                Decimal(10),
                alice.wallet_a,
                FiatAsset(usd, "USD"),
                Decimal(100),
                SENT_ON,
            ),
            Restrict(alice.wallet_a, alice.coin, Decimal(2), SENT_ON, "Pledged"),
        ):
            await post_operation(session, alice.owner, command)
        transfer = Transfer(
            alice.wallet_a, alice.wallet_b, alice.coin, Decimal(4), SENT_ON, SENT_ON
        )
        sent = await post_operation(session, alice.owner, transfer)
        posted = await repository.find_operation(session, sent)

    assert posted is not None
    assert [
        (lot.basis, leg.lot_status) for leg in posted.movements for lot in leg.lots
    ] == [("single_candidate", None), ("single_candidate", None)]


# A batch, whose balances are checked once, after its last posting.


async def test_a_batch_may_post_a_debit_before_the_credit_that_covers_it(
    api_uow: UnitOfWork, alice: Wallets
) -> None:
    deferred = DeferredChecks()

    async with api_uow.owner_transaction(alice.owner) as session:
        await post_operation(session, alice.owner, alice.transfer(), deferred=deferred)
        await post_operation(session, alice.owner, alice.funding(), deferred=deferred)
        await refuse_deferred(session, deferred)

    async with api_uow.owner_transaction(alice.owner) as session:
        count = await session.scalar(select(func.count()).select_from(operations))
    assert count == 2


async def test_a_batch_that_ends_short_is_refused_with_its_first_short_day(
    api_uow: UnitOfWork, alice: Wallets
) -> None:
    deferred = DeferredChecks()
    out = CashOut(alice.wallet_a, alice.coin, Decimal(1), SENT_ON)

    with pytest.raises(InsufficientQuantity) as refusal:
        async with api_uow.owner_transaction(alice.owner) as session:
            await post_operation(session, alice.owner, out, deferred=deferred)
            await post_operation(
                session, alice.owner, alice.transfer(), deferred=deferred
            )
            await post_operation(
                session, alice.owner, alice.funding(), deferred=deferred
            )
            await refuse_deferred(session, deferred)

    short = refusal.value.shortfall
    assert (short.account_id, short.on, short.quantity) == (
        alice.wallet_a,
        SENT_ON,
        Decimal("0.405"),
    )


async def test_a_batchs_correction_and_opening_are_checked_with_the_rest(
    api_uow: UnitOfWork, alice: Wallets
) -> None:
    """The void takes away what the payment spent, and the opening gives it back."""
    paid = CashOut(alice.wallet_a, alice.coin, Decimal(1), date(2026, 11, 5))
    opening = RecordSnapshot(
        alice.wallet_a,
        alice.coin,
        date(2026, 11, 2),
        Decimal(1),
        "opening",
        "Statement",
    )
    async with api_uow.owner_transaction(alice.owner) as session:
        funded = await post_operation(session, alice.owner, alice.funding())
        await post_operation(session, alice.owner, paid)
    void = Correction(1, "Never happened", None)

    async def batch(*, opened: bool) -> None:
        deferred = DeferredChecks()
        async with api_uow.owner_transaction(alice.owner) as session:
            await correct_operation(
                session, alice.owner, funded, void, deferred=deferred
            )
            if opened:
                await record_snapshot(session, alice.owner, opening, deferred=deferred)
            await refuse_deferred(session, deferred)

    with pytest.raises(InsufficientQuantity):
        await batch(opened=False)
    await batch(opened=True)


async def test_an_opening_in_a_batch_that_leaves_a_later_day_short_is_refused(
    api_uow: UnitOfWork, alice: Wallets
) -> None:
    opening = RecordSnapshot(
        alice.wallet_a,
        alice.coin,
        date(2026, 11, 4),
        Decimal("0.5"),
        "opening",
        "Statement",
    )
    paid = CashOut(alice.wallet_a, alice.coin, Decimal(1), date(2026, 11, 5))
    async with api_uow.owner_transaction(alice.owner) as session:
        await post_operation(session, alice.owner, alice.funding())
        await post_operation(session, alice.owner, paid)
    deferred = DeferredChecks()

    with pytest.raises(InsufficientQuantity):
        async with api_uow.owner_transaction(alice.owner) as session:
            await record_snapshot(session, alice.owner, opening, deferred=deferred)
            await refuse_deferred(session, deferred)


async def test_a_batch_may_lock_more_rows_than_a_statement_takes_parameters(
    api_uow: UnitOfWork, alice: Wallets
) -> None:
    """An import holds up to 500,000 items, and asyncpg sends 32,767 parameters at
    most."""
    many = [new_id() for _ in range(33_000)]
    async with api_uow.owner_transaction(alice.owner) as session:
        funded = await post_operation(session, alice.owner, alice.funding())

    async with api_uow.owner_transaction(alice.owner) as session:
        locked = await lock_operations(session, [*many, funded])
        await lock_for_posting(session, [alice.wallet_a], many)

    assert list(locked) == [funded]


async def test_a_batch_checks_the_lots_named_at_a_snapshot_mode_account_too(
    api_uow: UnitOfWork, alice: Wallets
) -> None:
    """Its legs never say what it holds, but its lots can't be drawn beyond their
    allocations there."""
    observed = new_id()
    async with api_uow.owner_transaction(alice.owner) as session:
        await session.execute(
            insert(accounts).values(
                owner_id=alice.owner,
                id=observed,
                kind="wallet",
                label="Observed",
                tracking_mode="snapshot",
                allow_negative=True,
            )
        )
        fiat = await ensure_fiat_assets(session, alice.owner, ["USD"])
        bought = await post_operation(
            session,
            alice.owner,
            Buy(
                custody_account_id=observed,
                asset_id=alice.coin,
                units=Decimal(2),
                cash_account_id=observed,
                trade_currency=FiatAsset(fiat["USD"], "USD"),
                trade_amount=Decimal(10),
                trade_on=SENT_ON,
            ),
        )
        found = await repository.find_operation(session, bought)
    assert found is not None
    lot = found.movements[0].lots[0].lot_id
    too_many = Transfer(
        observed,
        alice.wallet_b,
        alice.coin,
        Decimal(3),
        SENT_ON,
        SENT_ON,
        lots=(LotPortion(lot, Decimal(3)),),
    )
    deferred = DeferredChecks()

    with pytest.raises(LotAllocationConflict):
        async with api_uow.owner_transaction(alice.owner) as session:
            await post_operation(session, alice.owner, too_many, deferred=deferred)
            await refuse_deferred(session, deferred)

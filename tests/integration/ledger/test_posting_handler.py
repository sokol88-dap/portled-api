"""The shared posting path writes in its caller's transaction and never commits."""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

import pytest
from sqlalchemy import func, insert, select

from src.catalog.tables import accounts, assets
from src.common.errors import InvalidFields
from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork
from src.ledger import repository
from src.ledger.core.commands import CashIn, ItemisedFee, Transfer
from src.ledger.core.invariants import DailyNet
from src.ledger.posting_handler import post_operation
from src.ledger.tables import operation_revisions, operations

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
                }
            ],
        },
    )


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

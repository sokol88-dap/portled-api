"""What an import's commit posts (docs/import-pipeline.md#commit): the decision that
stands for each item, and the command an item or a joined pair becomes.

An item is posted as its owner has edited it. What it lacks, and what the ledger
refuses of it, is named as a field of the item: ``items.<item_id>.<field>``.
"""

from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal, localcontext
from re import Pattern
from typing import Final, Literal
from uuid import UUID

from src.catalog.core.deposit_terms import DepositTerms, ExpectedPayment
from src.common.decimals import (
    LEDGER_CONTEXT,
    STORABLE_DECIMAL_STRING,
    STORABLE_RATE_STRING,
)
from src.common.errors import (
    DUPLICATE_TERMS,
    INVALID_DATE,
    MISSING,
    NOT_APPLICABLE,
    SCALE_EXCEEDED,
    UNKNOWN_ASSET,
    UNKNOWN_CURRENCY,
    InvalidFields,
    UnresolvedItems,
)
from src.imports.core.checks import Counted, books_against_its_type, calendar_date
from src.imports.core.currencies import CURRENCIES
from src.imports.core.facts import TRADE_TYPES, Assets, ItemFacts, states_units
from src.imports.core.matching import (
    TARGET_KINDS,
    Decision,
    Outcome,
    ProposedDecision,
    Target,
)
from src.imports.core.reconciliation import is_net_income
from src.imports.core.results import DraftItem, DraftTerms
from src.ledger.core.commands import (
    Buy,
    CashIn,
    CashOut,
    Command,
    DisclosedAmount,
    Dividend,
    Fee,
    FiatAsset,
    Fx,
    FxLeg,
    IncomeComponents,
    Interest,
    ItemisedFee,
    RecordSnapshot,
    Release,
    Restrict,
    Sell,
    TaxWithheld,
    Transfer,
)
from src.ledger.core.corrections import Correction
from src.ledger.core.movements import BETWEEN_BUCKETS, ComponentKind, Movement
from src.ledger.core.posting import PostingPlan, plan_operation

RECEIPT_REASON: Final = "The receipt is documented by an imported statement."

# The order of a day's postings: its balances, then what brings units before what
# takes them (docs/import-pipeline.md#posting-order).
_RANKS: Final[Mapping[str, int]] = {
    "cash_in": 1,
    "interest": 1,
    "dividend": 1,
    "buy": 2,
    "transfer": 3,
    "fx": 3,
    "sell": 4,
    "cash_out": 5,
    "fee": 5,
    "tax_withheld": 5,
    "restrict": 5,
    "release": 5,
}

# Income may name the asset it is paid on.
_INCOME_TYPES: Final = frozenset({"interest", "dividend"})

# A field at fault, as ``(name, reason)``.
type Refusal = tuple[str, str]


# Which decision stands.


@dataclass(frozen=True, slots=True)
class Standing:
    """What the last checks and matching left of an item, of the kind its owner has
    edited it to."""

    item_id: UUID
    kind: str
    is_blocked: bool
    proposal: ProposedDecision | None


@dataclass(frozen=True, slots=True)
class Receipt:
    """The day a pending transfer was received, and the transfer's revision when the
    receipt was matched with it."""

    received_on: date
    expected_revision: int


@dataclass(frozen=True, slots=True)
class Unit:
    """One item, or two joined legs, by ``seq``, and the decision that stands for it.
    ``is_decided`` says whether its owner made it, or it is the proposal of a clear
    item."""

    seqs: tuple[int, ...]
    decision: Literal["create", "link", "skip"]
    is_decided: bool
    target: Target | None = None
    receipt: Receipt | None = None
    adopt_as_opening: bool = False


def units(
    items: Mapping[int, Standing], decisions: Mapping[int, Decision]
) -> list[Unit]:
    """The items as units, in the document's order. An item without a decision takes
    its proposal if it is clear: it has one, and no blocking issue, and the same
    goes for the leg it is joined to. Any other undecided item is unresolved."""
    seqs = {standing.item_id: seq for seq, standing in items.items()}
    found: list[Unit] = []
    unresolved: list[UUID] = []
    for seq, standing in sorted(items.items()):
        decision, proposal = decisions.get(seq), standing.proposal
        if decision is not None:
            partner = decision.with_seq
            unit = _decided(seq, decision, proposal)
        else:
            named = None if proposal is None else proposal.with_item_id
            partner = None if named is None else seqs[named]
            legs = [standing] if partner is None else [standing, items[partner]]
            if proposal is None or any(leg.is_blocked for leg in legs):
                unresolved.append(standing.item_id)
                continue
            unit = _proposed(seq, standing.kind, proposal)
        # The first leg stands for the pair: both have the same decision.
        if partner is None:
            found.append(unit)
        elif partner > seq:
            found.append(replace(unit, seqs=(seq, partner)))
    if unresolved:
        raise UnresolvedItems(tuple(unresolved))
    return found


def _decided(seq: int, decision: Decision, proposal: ProposedDecision | None) -> Unit:
    """A decided link's proposal is that link, with the receipt matching found."""
    is_link = decision.decision == "link"
    return Unit(
        (seq,),
        decision.decision,
        is_decided=True,
        target=decision.target,
        receipt=_receipt(proposal) if is_link else None,
        adopt_as_opening=decision.adopt_as_opening,
    )


def _proposed(seq: int, kind: str, proposal: ProposedDecision) -> Unit:
    target_id = proposal.target_id
    return Unit(
        (seq,),
        proposal.decision,
        is_decided=False,
        target=None if target_id is None else Target(TARGET_KINDS[kind], target_id),
        receipt=_receipt(proposal),
    )


def _receipt(proposal: ProposedDecision | None) -> Receipt | None:
    if (
        proposal is None
        or proposal.received_on is None
        or proposal.expected_revision is None
    ):
        return None
    return Receipt(proposal.received_on, proposal.expected_revision)


def accepted(found: Iterable[Unit], revision: int) -> dict[int, Decision]:
    """The decisions, by ``seq``, of the clear items whose proposal the commit of the
    import at ``revision`` takes: what their owner would have decided there."""
    return {
        seq: Decision(
            unit.decision,
            revision,
            unit.target,
            with_seq=next((each for each in unit.seqs if each != seq), None),
        )
        for unit in found
        if not unit.is_decided
        for seq in unit.seqs
    }


@dataclass(frozen=True, slots=True)
class Outdated:
    """What the owner's records no longer bear out: the ``undecided`` items whose
    proposal has changed, and whether a decided link's receipt has."""

    undecided: tuple[UUID, ...] = ()
    receipts: bool = False

    def __bool__(self) -> bool:
        return bool(self.undecided) or self.receipts


def outdated(
    found: Iterable[Unit], items: Mapping[int, Standing], outcomes: Iterable[Outcome]
) -> Outdated:
    """Compare what the units rest on with what matching finds now, ``outcomes``. The
    owner's own decision stands whatever matching finds, but a receipt is taken
    against one revision of its transfer."""
    now = {outcome.item_id: outcome.proposal for outcome in outcomes}
    undecided: list[UUID] = []
    receipts = False
    for unit in found:
        legs = [items[seq] for seq in unit.seqs]
        if not unit.is_decided:
            undecided += [
                leg.item_id for leg in legs if now[leg.item_id] != leg.proposal
            ]
        elif unit.decision == "link":
            first = legs[0]
            receipts |= _receipt(now[first.item_id]) != unit.receipt
    return Outdated(tuple(undecided), receipts)


def reproposed(
    items: Mapping[int, Standing],
    decisions: Mapping[int, Decision],
    outcomes: Iterable[Outcome],
) -> set[UUID]:
    """The undecided items that matching now proposes something else for, or
    nothing."""
    now = {outcome.item_id: outcome.proposal for outcome in outcomes}
    return {
        standing.item_id
        for seq, standing in items.items()
        if seq not in decisions and now[standing.item_id] != standing.proposal
    }


# What a unit becomes.


def cash_currencies(items: Iterable[DraftItem]) -> set[str]:
    """The known currencies of the cash that creating the items posts, or records the
    balance of. The currency of moved units only values them, and terms post
    nothing."""
    return {
        item.currency
        for item in items
        if item.currency in CURRENCIES
        and item.kind != "contract_terms"
        and not states_units(item)
    }


@dataclass(frozen=True, slots=True)
class Stated:
    """An item as its owner has edited it, and as matching reads it."""

    item: DraftItem
    facts: ItemFacts

    @property
    def day_field(self) -> str:
        """The field that ``facts.day`` comes from."""
        only_valued = self.item.booked_on is None and self.item.value_on is not None
        return "value_on" if only_valued else "booked_on"

    @property
    def quantity_field(self) -> str:
        """The field that ``facts.quantity`` comes from."""
        return "quantity" if self.facts.units else "amount"


@dataclass(frozen=True, slots=True)
class NewTerms:
    """A version of a term deposit's terms."""

    account_id: UUID
    terms: DepositTerms


@dataclass(frozen=True, slots=True)
class Completion:
    """The correction that completes a pending transfer."""

    operation_id: UUID
    correction: Correction


@dataclass(frozen=True, slots=True)
class Posting:
    """What a unit posts, on the day that places it among the others. ``accounts``
    are those a new record is written at, and ``legs`` those its operation plans.
    ``named_after`` maps a field of the record to the item, by its ID, and the
    item's field that it comes from."""

    seq: int
    item_id: UUID
    record: Command | RecordSnapshot | NewTerms | Completion
    on: date
    rank: int
    accounts: frozenset[UUID] = frozenset()
    legs: tuple[Movement, ...] = ()
    document_date: date | None = None
    named_after: Mapping[str, tuple[UUID, str]] = field(
        default_factory=dict[str, tuple[UUID, str]]
    )

    def path(self, name: str) -> str:
        """The field of an item that the record's field ``name`` comes from. One that
        no item states is the first item's."""
        item_id, stated = self.named_after.get(name, (self.item_id, name))
        return item_path(item_id, stated)


def item_path(item_id: UUID, name: str) -> str:
    return f"items.{item_id}.{name}"


def posting(
    unit: Unit, stated: Mapping[int, Stated], assets: Assets, source: str
) -> Posting:
    """The record that creating the unit posts. ``source`` says where a balance comes
    from. Refused with every field at fault, those of the ledger's own plan
    included."""
    legs = [stated[seq] for seq in unit.seqs]
    refused = [
        (item_path(leg.facts.item_id, name), reason)
        for leg in legs
        for name, reason in _refusals(leg, assets, alone=len(legs) == 1)
    ]
    if refused:
        raise InvalidFields(*refused)
    [first, *_] = legs
    match first.item.kind:
        case "contract_terms":
            return _terms(first)
        case "balance_snapshot":
            return _balance(first, source, adopt=unit.adopt_as_opening)
        case _:
            pass
    if len(legs) == 2:
        sent, received = sorted(legs, key=lambda leg: leg.facts.direction == "in")
        command, names = _joined(sent, received)
    else:
        command, names = _alone(first, assets)
    found = Posting(
        first.facts.seq,
        first.facts.item_id,
        command,
        # Its day and its accounts are the plan's.
        date.max,
        _RANKS[command.operation_type],
        document_date=next(
            filter(None, (calendar_date(leg.item.document_date) for leg in legs)), None
        ),
        named_after=names,
    )
    plan = _plan(command, found)
    return replace(
        found, on=plan.occurred_on, accounts=plan.accounts, legs=plan.movements
    )


def colliding_terms(postings: Iterable[Posting]) -> list[Refusal]:
    """The items that state terms for one account and day, as fields at fault. A
    version is its account's and its day's, so the last of them would replace the
    others, which their owner approved as well."""
    versions: defaultdict[tuple[UUID, date], list[Posting]] = defaultdict(list)
    for each in postings:
        if isinstance(each.record, NewTerms):
            version = each.record.account_id, each.record.terms.effective_on
            versions[version].append(each)
    return [
        (each.path("terms.effective_on"), DUPLICATE_TERMS)
        for stating in versions.values()
        if len(stating) > 1
        for each in stating
    ]


def _plan(command: Command, for_: Posting) -> PostingPlan:
    """The ledger's plan, which names the items' fields if it refuses the command."""
    try:
        return plan_operation(command)
    except InvalidFields as refusal:
        raise InvalidFields(
            *((for_.path(name), reason) for name, reason in refusal.fields)
        ) from None


def completion(unit: Unit, recorded: Transfer, stated: Mapping[int, Stated]) -> Posting:
    """The correction that gives the ``recorded`` transfer the day the unit says it
    was received on, and leaves its other facts."""
    assert unit.target is not None
    assert unit.receipt is not None
    [received, *_] = [
        stated[seq] for seq in unit.seqs if stated[seq].facts.direction == "in"
    ]
    received_on = unit.receipt.received_on
    completed = replace(recorded, received_on=received_on)
    found = Posting(
        received.facts.seq,
        received.facts.item_id,
        Completion(
            unit.target.id,
            Correction(unit.receipt.expected_revision, RECEIPT_REASON, completed),
        ),
        received_on,
        _RANKS["transfer"],
        document_date=calendar_date(received.item.document_date),
        named_after={"received_on": (received.facts.item_id, received.day_field)},
    )
    return replace(found, legs=_plan(completed, found).movements)


# What an item lacks.


def _refusals(leg: Stated, assets: Assets, *, alone: bool) -> Iterator[Refusal]:
    """Every field that posting the item takes and that it lacks, or states in a
    form the ledger can't hold."""
    item, facts = leg.item, leg.facts
    if facts.account_id is None:
        yield "account_id", MISSING
    if item.kind == "contract_terms":
        yield from _terms_refusals(item.terms)
        return
    yield from _day_refusals(leg)
    if item.type in TRADE_TYPES:
        yield from _trade_refusals(item, assets)
    else:
        yield from _number_refusals(
            leg.quantity_field, item.quantity if facts.units else item.amount
        )
        if facts.units and facts.asset_id is None:
            yield "asset_hint", UNKNOWN_ASSET
        elif not facts.units:
            yield from _currency_refusals("currency", item.currency)
            if item.type in _INCOME_TYPES and item.asset_hint is not None:
                yield from _hint_refusals(item.asset_hint, assets)
    if item.kind == "operation":
        yield from _operation_refusals(leg, alone=alone)


def _operation_refusals(leg: Stated, *, alone: bool) -> Iterator[Refusal]:
    item, facts = leg.item, leg.facts
    if item.direction is None and item.type not in BETWEEN_BUCKETS:
        yield "direction", MISSING
    elif books_against_its_type(item):
        yield "direction", NOT_APPLICABLE
    # Nothing says whether a component is in the amount, apart from net income's.
    elif item.components and not is_net_income(
        item, Counted(facts.signed, item.currency)
    ):
        yield "components", NOT_APPLICABLE
    if alone and facts.needs_other_leg:
        yield "with_item_id", MISSING
    elif alone and item.type == "transfer" and facts.counter_id is None:
        yield "counter_account_id", MISSING


def _day_refusals(leg: Stated) -> Iterator[Refusal]:
    if leg.facts.day is None:
        states_none = leg.item.booked_on is None and leg.item.value_on is None
        yield leg.day_field, MISSING if states_none else INVALID_DATE
    elif _is_at_the_start(leg.item) and leg.facts.day == date.min:
        # The balance of the day before, which no calendar has.
        yield leg.day_field, INVALID_DATE
    if (
        leg.item.document_date is not None
        and calendar_date(leg.item.document_date) is None
    ):
        yield "document_date", INVALID_DATE


def _trade_refusals(item: DraftItem, assets: Assets) -> Iterator[Refusal]:
    yield from _number_refusals("amount", item.amount)
    yield from _currency_refusals("currency", item.currency)
    if item.asset_hint is None:
        yield "asset_hint", MISSING
    else:
        yield from _hint_refusals(item.asset_hint, assets)
    yield from _number_refusals("quantity", item.quantity)


def _hint_refusals(stated: str, assets: Assets) -> Iterator[Refusal]:
    if stated not in assets.identified:
        yield "asset_hint", UNKNOWN_ASSET


def _terms_refusals(terms: DraftTerms | None) -> Iterator[Refusal]:
    if terms is None:
        yield "terms", MISSING
        return
    if terms.effective_on is None:
        yield "terms.effective_on", MISSING
    dates = [("effective_on", terms.effective_on), ("maturity_on", terms.maturity_on)]
    dates += [
        (f"expected_payments.{index}.due_on", payment.due_on)
        for index, payment in enumerate(terms.expected_payments)
    ]
    for name, stated in dates:
        if stated is not None and calendar_date(stated) is None:
            yield f"terms.{name}", INVALID_DATE
    yield from _number_refusals("terms.rate", terms.rate, STORABLE_RATE_STRING)
    if terms.rate_unit is None:
        yield "terms.rate_unit", MISSING
    for index, payment in enumerate(terms.expected_payments):
        path = f"terms.expected_payments.{index}"
        yield from _number_refusals(f"{path}.amount", payment.amount)
        yield from _currency_refusals(f"{path}.currency", payment.currency)


def _number_refusals(
    name: str, stated: str | None, storable: Pattern[str] = STORABLE_DECIMAL_STRING
) -> Iterator[Refusal]:
    if stated is None:
        yield name, MISSING
    elif not storable.fullmatch(stated):
        yield name, SCALE_EXCEEDED


def _currency_refusals(name: str, stated: str | None) -> Iterator[Refusal]:
    if stated is None:
        yield name, MISSING
    elif stated not in CURRENCIES:
        yield name, UNKNOWN_CURRENCY


# The records. What they take, ``_refusals`` has checked.


def _terms(leg: Stated) -> Posting:
    terms = leg.item.terms
    assert terms is not None
    assert terms.effective_on is not None
    assert terms.rate is not None
    assert terms.rate_unit is not None
    effective_on = date.fromisoformat(terms.effective_on)
    version = DepositTerms(
        effective_on=effective_on,
        rate=Decimal(terms.rate),
        rate_unit=terms.rate_unit,
        maturity_on=calendar_date(terms.maturity_on),
        compounding=terms.compounding,
        # The document's words, which the API never interprets (ADR-0024).
        notes=terms.top_ups,
        renewal=terms.renewal,
        early_withdrawal=terms.early_withdrawal,
        expected_payments=tuple(
            ExpectedPayment(
                date.fromisoformat(payment.due_on),
                Decimal(payment.amount),
                payment.currency,
                payment.kind,
            )
            for payment in terms.expected_payments
        ),
    )
    return Posting(
        leg.facts.seq,
        leg.facts.item_id,
        NewTerms(_account(leg), version),
        effective_on,
        rank=0,
        accounts=frozenset({_account(leg)}),
    )


def _balance(leg: Stated, source: str, *, adopt: bool) -> Posting:
    """A balance at the start of a day is the one at the end of the day before
    (docs/accounting.md#statement-checkpoints). It anchors the ledger only if its
    owner adopts it."""
    observed_on = _on(leg)
    if _is_at_the_start(leg.item):
        observed_on -= timedelta(days=1)
    document_date = calendar_date(leg.item.document_date)
    record = RecordSnapshot(
        _account(leg),
        _asset(leg),
        observed_on,
        _quantity(leg),
        "opening" if adopt else "statement",
        source,
        document_date=document_date,
        adopt_as_opening=adopt,
    )
    return Posting(
        leg.facts.seq,
        leg.facts.item_id,
        record,
        observed_on,
        rank=0,
        accounts=frozenset({_account(leg)}),
        document_date=document_date,
        named_after=_names({"observed_on": (leg, leg.day_field)}),
    )


type _Built = tuple[Command, Mapping[str, tuple[UUID, str]]]


def _joined(sent: Stated, received: Stated) -> _Built:
    """Two legs as one operation. A transfer that delivers less than was sent took a
    fee on the way, which is charged at the sender."""
    if sent.item.type == "fx":
        return Fx(_fx_leg(sent), _fx_leg(received)), _names(
            {
                "debit.amount": (sent, sent.quantity_field),
                "debit.booked_on": (sent, sent.day_field),
                "credit.amount": (received, received.quantity_field),
                "credit.booked_on": (received, received.day_field),
            }
        )
    with localcontext(LEDGER_CONTEXT):
        taken = _quantity(sent) - _quantity(received)
    fees = (ItemisedFee(_account(sent), _asset(sent), taken),) if taken else ()
    command = Transfer(
        from_account_id=_account(sent),
        to_account_id=_account(received),
        asset_id=_asset(sent),
        quantity=_quantity(received),
        sent_on=_on(sent),
        received_on=_on(received),
        fees=fees,
    )
    return command, _names(
        {
            "quantity": (received, received.quantity_field),
            "fees.0.quantity": (sent, sent.quantity_field),
            "sent_on": (sent, sent.day_field),
            "received_on": (received, received.day_field),
            "to_account_id": (received, "account_id"),
        }
    )


def _fx_leg(leg: Stated) -> FxLeg:
    return FxLeg(_account(leg), _asset(leg), _quantity(leg), _on(leg))


def _alone(leg: Stated, assets: Assets) -> _Built:
    type_ = leg.item.type
    if type_ == "transfer":
        return _pending(leg)
    if type_ == "buy" or type_ == "sell":
        return _trade(leg, assets)
    if type_ in _INCOME_TYPES:
        return _income(leg, assets)
    if type_ == "restrict" or type_ == "release":
        return _restriction(leg)
    # An item without a type is never created (core.review.refusal).
    assert type_ is not None
    command, quantity = _CASH[type_]
    return command(_account(leg), _asset(leg), _quantity(leg), _on(leg)), _names(
        {
            quantity: (leg, leg.quantity_field),
            "booked_on": (leg, leg.day_field),
        }
    )


# The types of one leg that move an amount, and what the ledger calls it.
_CASH: Final[
    Mapping[str, tuple[Callable[[UUID, UUID, Decimal, date], Command], str]]
] = {
    "cash_in": (CashIn, "quantity"),
    "cash_out": (CashOut, "quantity"),
    "fee": (Fee, "amount"),
    "tax_withheld": (TaxWithheld, "amount"),
}


def _pending(leg: Stated) -> _Built:
    """A sending whose receipt isn't documented yet."""
    assert leg.facts.counter_id is not None
    command = Transfer(
        _account(leg), leg.facts.counter_id, _asset(leg), _quantity(leg), _on(leg)
    )
    return command, _names(
        {
            "quantity": (leg, leg.quantity_field),
            "sent_on": (leg, leg.day_field),
            "to_account_id": (leg, "counter_account_id"),
        }
    )


def _trade(leg: Stated, assets: Assets) -> _Built:
    """Its units and its cash are both at the item's account."""
    item, account_id = leg.item, _account(leg)
    assert item.currency is not None
    assert item.asset_hint is not None
    assert item.amount is not None
    assert item.quantity is not None
    asset_id = assets.identified[item.asset_hint]
    cash_id = assets.fiat[item.currency]
    amount = Decimal(item.amount).copy_abs()
    traded = Decimal(item.quantity).copy_abs()
    names: dict[str, tuple[Stated, str]] = {
        "asset_id": (leg, "asset_hint"),
        "units": (leg, "quantity"),
        "trade_on": (leg, leg.day_field),
    }
    if item.type == "buy":
        bought = Buy(
            custody_account_id=account_id,
            asset_id=asset_id,
            units=traded,
            cash_account_id=account_id,
            trade_currency=FiatAsset(cash_id, item.currency),
            trade_amount=amount,
            trade_on=_on(leg),
        )
        return bought, _names({**names, "trade_amount": (leg, "amount")})
    sold = Sell(
        custody_account_id=account_id,
        asset_id=asset_id,
        units=traded,
        cash_account_id=account_id,
        cash_asset_id=cash_id,
        proceeds=amount,
        trade_on=_on(leg),
    )
    return sold, _names({**names, "proceeds": (leg, "amount")})


def _income(leg: Stated, assets: Assets) -> _Built:
    """The net amount, with the parts it nets. A security the item names, such as a
    dividend's share, is what it is paid on, unless it is paid in it."""
    item = leg.item
    paid_on = None if leg.facts.units else item.asset_hint

    def disclosed(kind: ComponentKind) -> tuple[DisclosedAmount, ...]:
        return tuple(
            # A deduction may be written negative.
            DisclosedAmount(_asset(leg), Decimal(part.amount).copy_abs())
            for part in item.components
            if part.component == kind
        )

    income = Interest if item.type == "interest" else Dividend
    command = income(
        _account(leg),
        _asset(leg),
        _quantity(leg),
        _on(leg),
        IncomeComponents(
            next(iter(disclosed("gross")), None),
            disclosed("withholding"),
            disclosed("fee"),
        ),
        None if paid_on is None else assets.identified[paid_on],
    )
    return command, _names(
        {
            "net_amount": (leg, leg.quantity_field),
            "booked_on": (leg, leg.day_field),
        }
    )


def _restriction(leg: Stated) -> _Built:
    """Its evidence is what the document says of the row."""
    evidence = leg.item.description or leg.item.evidence[0].excerpt
    restriction = Restrict if leg.item.type == "restrict" else Release
    command = restriction(
        _account(leg), _asset(leg), _quantity(leg), _on(leg), evidence
    )
    return command, _names(
        {"quantity": (leg, leg.quantity_field), "on": (leg, leg.day_field)}
    )


def _names(
    stated: Mapping[str, tuple[Stated, str]],
) -> Mapping[str, tuple[UUID, str]]:
    return {
        name: (leg.facts.item_id, stated_as)
        for name, (leg, stated_as) in stated.items()
    }


def _is_at_the_start(item: DraftItem) -> bool:
    return item.kind == "balance_snapshot" and item.balance_role == "opening"


def _account(leg: Stated) -> UUID:
    assert leg.facts.account_id is not None
    return leg.facts.account_id


def _asset(leg: Stated) -> UUID:
    assert leg.facts.asset_id is not None
    return leg.facts.asset_id


def _quantity(leg: Stated) -> Decimal:
    assert leg.facts.quantity is not None
    return leg.facts.quantity


def _on(leg: Stated) -> date:
    assert leg.facts.day is not None
    return leg.facts.day

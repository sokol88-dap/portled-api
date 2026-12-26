"""An idempotency key's fingerprint of the request body (docs/accounting.md#idempotency)."""

import json
from collections.abc import Mapping
from typing import Any

import pytest
from pydantic import TypeAdapter

from src.api.schemas import RequestModel
from src.common.fingerprints import fingerprint
from src.ledger.schemas import (
    CorrectionRequest,
    OperationRequest,
    SnapshotRequest,
    TransferRequest,
)
from src.portfolio.schemas import QuoteRequest

type Json = dict[str, Any]

OPERATIONS: TypeAdapter[OperationRequest] = TypeAdapter(OperationRequest)


def test_the_order_of_keys_never_changes_the_fingerprint() -> None:
    sent = {"type": "cash_in", "fees": [{"quantity": "1", "account_id": "a"}]}
    reordered = {"fees": [{"account_id": "a", "quantity": "1"}], "type": "cash_in"}

    assert fingerprint(sent) == fingerprint(reordered)


def test_another_value_changes_the_fingerprint() -> None:
    assert fingerprint({"quantity": "1"}) != fingerprint({"quantity": "1.0"})


TRANSFER: dict[str, object] = {
    "type": "transfer",
    "from_account_id": "0193a6c1-0000-7000-8000-00000000000b",
    "to_account_id": "0193a6c1-0000-7000-8000-00000000000c",
    "asset_id": "0193a6c1-0000-7000-8000-0000000000a1",
    "quantity": "4",
    "sent_on": "2024-06-11",
}


def validated(body: Mapping[str, object]) -> dict[str, object]:
    """The body as ``ledger.service.create_operation`` fingerprints it."""
    dumped: dict[str, object] = TransferRequest.model_validate(body).model_dump(
        mode="json"
    )
    return dumped


def test_a_transfer_without_lots_keeps_its_fingerprint_from_before_lots() -> None:
    """A key stored before ``lots`` existed still replays its transfer."""
    before_lots: dict[str, object] = {**TRANSFER, "received_on": None, "fees": []}

    assert fingerprint(validated(TRANSFER)) == fingerprint(before_lots)
    assert fingerprint(validated({**TRANSFER, "lots": []})) == fingerprint(before_lots)


def test_lots_named_change_a_transfers_fingerprint() -> None:
    lots = [{"lot_id": "0193a6c1-0000-7000-8000-0000000000f1", "quantity": "4"}]

    assert fingerprint(validated({**TRANSFER, "lots": lots})) != fingerprint(
        validated(TRANSFER)
    )


def test_a_fee_without_lots_keeps_its_fingerprint_from_before_lots() -> None:
    fee = {"account_id": "0193a6c1-0000-7000-8000-00000000000b", "quantity": "1"}
    fee_asset = {"asset_id": "0193a6c1-0000-7000-8000-0000000000a1"}
    body = {**TRANSFER, "fees": [{**fee, **fee_asset}]}
    before_lots: dict[str, object] = {
        **TRANSFER,
        "received_on": None,
        "fees": [{**fee, **fee_asset, "booked_on": None}],
    }

    assert fingerprint(validated(body)) == fingerprint(before_lots)


RELATED: dict[str, tuple[dict[str, object], str]] = {
    "interest": (
        {
            "type": "interest",
            "account_id": "0193a6c1-0000-7000-8000-00000000000b",
            "asset_id": "0193a6c1-0000-7000-8000-0000000000a1",
            "net_amount": "20",
            "booked_on": "2026-10-31",
        },
        "related_asset_id",
    ),
    "fee": (
        {
            "type": "fee",
            "account_id": "0193a6c1-0000-7000-8000-00000000000b",
            "asset_id": "0193a6c1-0000-7000-8000-0000000000a1",
            "amount": "2",
            "booked_on": "2026-10-31",
        },
        "related_operation_id",
    ),
}


@pytest.mark.parametrize("kind", RELATED)
def test_an_operation_naming_no_related_record_keeps_its_fingerprint(
    kind: str,
) -> None:
    """A key stored before the related fields existed still replays its operation."""
    body, field = RELATED[kind]

    dumped = OPERATIONS.validate_python(body).model_dump(mode="json")

    assert field not in dumped


@pytest.mark.parametrize("kind", RELATED)
def test_a_related_record_changes_the_fingerprint(kind: str) -> None:
    body, field = RELATED[kind]
    related = {**body, field: "0193a6c1-0000-7000-8000-0000000000f1"}

    assert fingerprint(
        OPERATIONS.validate_python(related).model_dump(mode="json")
    ) != fingerprint(OPERATIONS.validate_python(body).model_dump(mode="json"))


ACCOUNT = "0193a6c1-0000-7000-8000-00000000000b"
OTHER_ACCOUNT = "0193a6c1-0000-7000-8000-00000000000c"
ASSET = "0193a6c1-0000-7000-8000-0000000000a1"
OTHER_ASSET = "0193a6c1-0000-7000-8000-0000000000a2"
LOTS: list[Json] = [
    {"lot_id": "0193a6c1-0000-7000-8000-0000000000f1", "quantity": "1.50"}
]
FEES: list[Json] = [
    {
        "account_id": ACCOUNT,
        "asset_id": ASSET,
        "quantity": "0.25",
        "booked_on": "2026-10-30",
        "lots": LOTS,
    },
    {"account_id": OTHER_ACCOUNT, "asset_id": OTHER_ASSET, "quantity": "3"},
]
DISCLOSED: Json = {"asset_id": ASSET, "amount": "2.50", "account_id": OTHER_ACCOUNT}
CASH: Json = {"account_id": ACCOUNT, "quantity": "100.00", "booked_on": "2026-10-31"}
TRADE: Json = {
    "custody_account_id": ACCOUNT,
    "asset_id": ASSET,
    "units": "10",
    "cash_account_id": OTHER_ACCOUNT,
    "trade_on": "2026-10-28",
    "settle_on": "2026-10-30",
    "fees": FEES,
}
INCOME: Json = {
    "account_id": ACCOUNT,
    "asset_id": ASSET,
    "net_amount": "20.00",
    "booked_on": "2026-10-31",
    "components": {
        "gross": DISCLOSED,
        "withholding": [DISCLOSED, {"asset_id": OTHER_ASSET, "amount": "1"}],
        "fees": [{"asset_id": OTHER_ASSET, "amount": "0.5"}],
    },
    "related_asset_id": OTHER_ASSET,
}
CHARGE: Json = {
    "account_id": ACCOUNT,
    "asset_id": ASSET,
    "amount": "1.50",
    "booked_on": "2026-10-31",
    "related_operation_id": "0193a6c1-0000-7000-8000-0000000000e1",
}
RESTRICTION: Json = {
    "account_id": ACCOUNT,
    "asset_id": ASSET,
    "quantity": "2",
    "on": "2026-10-31",
    "evidence": "Wallet A statement: 2 coins pledged",
}
# One full body of each type, with an asset in every place that takes one.
FULL_BODIES: dict[str, Json] = {
    "cash_in": {"type": "cash_in", **CASH, "asset_id": ASSET},
    "cash_in_by_currency": {"type": "cash_in", **CASH, "currency": "USD"},
    "cash_out": {"type": "cash_out", **CASH, "asset_id": ASSET},
    "cash_out_by_currency": {"type": "cash_out", **CASH, "currency": "USD"},
    "transfer": {
        "type": "transfer",
        "from_account_id": ACCOUNT,
        "to_account_id": OTHER_ACCOUNT,
        "asset_id": ASSET,
        "quantity": "4",
        "sent_on": "2026-10-28",
        "received_on": "2026-10-30",
        "lots": LOTS,
        "fees": FEES,
    },
    "fx": {
        "type": "fx",
        "debit": {
            "account_id": ACCOUNT,
            "asset_id": ASSET,
            "amount": "1000",
            "booked_on": "2026-10-28",
        },
        "credit": {
            "account_id": OTHER_ACCOUNT,
            "asset_id": OTHER_ASSET,
            "amount": "2700.00",
            "booked_on": "2026-10-29",
        },
        "fees": FEES,
    },
    "buy": {"type": "buy", **TRADE, "trade_amount": "1000", "trade_currency": "USD"},
    "sell": {
        "type": "sell",
        **TRADE,
        "proceeds": "1000",
        "currency": "USD",
        "lots": LOTS,
    },
    "interest": {"type": "interest", **INCOME},
    "dividend": {"type": "dividend", **INCOME},
    "fee": {"type": "fee", **CHARGE},
    "tax_withheld": {"type": "tax_withheld", **CHARGE},
    "restrict": {"type": "restrict", **RESTRICTION},
    "release": {"type": "release", **RESTRICTION},
}

# What each body's fingerprint was before step 5.5.1 gave it ``currency``, posted and
# as a correction's replacement. Never recompute them: keys are stored under them.
FINGERPRINTS: dict[str, tuple[str, str]] = {
    "cash_in": (
        "be18603acff157224db864abb91d55c126d5a291d2e6c5116103f51b6661b6ab",
        "a59f0e9ba18c3b6555407daebf94e57e16d4d87cf737063091bf20f220be3d84",
    ),
    "cash_in_by_currency": (
        "1306bc4acfe62240ce22a35d1ce1a868560f0226b84e9b7c7734002e5cff16a2",
        "ef3b5650a201aedf448a563e1a454c5ea5b4147771d0047b89009637ca75ce97",
    ),
    "cash_out": (
        "5f535152edb0fdc75d11d199bc23e2531ce38ab1be70233e250c002d71bccc49",
        "681505808a81e0997805744d31d3c0b01d0ad409d437202aceef9791dd534484",
    ),
    "cash_out_by_currency": (
        "3b3cb4f4427c2c66ff858094bce87f5004df61ee24c5d3feb6c7bc2d5700f731",
        "b19672554085f70a114e71fca7e3d05c880ea94b4cebd424755055638ed1f9ce",
    ),
    "transfer": (
        "c0e02a17d6e32de9e8ce8b9012c17bbd0d9b34cc437e66206527ff911ad50dd8",
        "82fd0852fc9d05d71841d6e5ed5ed945f0ec68948517fde69e94d3b85b8253f4",
    ),
    "fx": (
        "57d8aced1982cd4da68186de9541679b5df355e1864f5122b1a40bc686cb483c",
        "b7b82eb741031aa2f712cd79ae0a04e9615125d9804f94fe7ca596ccb99aafb1",
    ),
    "buy": (
        "33fb9fad2aae6bf2f2a435e5be657cfd5014e3f8f4d9449182589995a6fc125d",
        "f623dda90114bebec58efcdf05349ca9ebd391f4aa36a9642d7e060e80ed12fd",
    ),
    "sell": (
        "43cf15f78ffb3272504a297468210db2ac02f8e9658b17dfcad51b392862958d",
        "bfc2ef3dee411d33716ab15b3145b5779232a7e7e81179cc1df294bd04d4cec5",
    ),
    "interest": (
        "f4062bbc635ed5c5b9d96a0f4dee8ea3e9c43aed82fbb1eae2c110c65b2c8bba",
        "e40680ee7a6d2aa4fc2ae689a2fa1a3b7a3e0dc058addbe36f4effe57770dd67",
    ),
    "dividend": (
        "e08ebc5f64e43710973446c0c52359054f56d19811ec9af9471c5c4322b43b47",
        "ab407f58e726722c1f1dac95c56e7f9a6f4221fa7720433cb998290ba9e70384",
    ),
    "fee": (
        "3f0754e7a0db072bed60548c1f2b6c51b8fa95e9a2831b173ab984679a2af3ac",
        "31098412a0c067c1447042387e897160b4f767c1ba46d3481871e600f4fb5d93",
    ),
    "tax_withheld": (
        "a767e19cc5a5cb2047c8b8d0b4909febe26f804cd439f8f49e84669a9e479b81",
        "d2d7b313e8ee13bed2278d68cddcb3f9424c23fc4ac48539baaab7dee1ce2159",
    ),
    "restrict": (
        "944f42cfb0b422e78f71bef502b15f225ed0802468012a91a2ce0d158a68a88e",
        "a8bd40bbec870f8d548b17795eac58769e55d6565245b8eaeb940d81039e3c30",
    ),
    "release": (
        "2bc80dca28680305b5d36cf627bc72f818a7aa072bc2a9ecca9121ba9de8b539",
        "bcb95cf91f6df669ddae867d7311fc5d3c2bb8c4f8c41190ea95952010b630bf",
    ),
}


def posted(body: Json) -> str:
    return fingerprint(OPERATIONS.validate_python(body).model_dump(mode="json")).hex()


def replacing(body: Json) -> str:
    correction = {"expected_revision": 1, "reason": "Wrong amount", "replace": body}
    return fingerprint(
        CorrectionRequest.model_validate(correction).model_dump(mode="json")
    ).hex()


@pytest.mark.parametrize("name", FULL_BODIES)
def test_a_body_keeps_its_fingerprint_from_before_currencies(name: str) -> None:
    """A key stored before ``currency`` stood beside ``asset_id`` still replays."""
    body = FULL_BODIES[name]

    assert (posted(body), replacing(body)) == FINGERPRINTS[name]


# Each place that takes a currency since step 5.5.1.
PLACES = [
    ("transfer", "fees.0"),
    ("fx", "debit"),
    ("fx", "credit"),
    ("fx", "fees.1"),
    ("buy", "fees.0"),
    ("sell", "fees.1"),
    ("interest", ""),
    ("interest", "components.gross"),
    ("interest", "components.withholding.1"),
    ("interest", "components.fees.0"),
    ("dividend", ""),
    ("dividend", "components.gross"),
    ("fee", ""),
    ("tax_withheld", ""),
]


def with_currency(body: Json, place: str, currency: str | None) -> Json:
    """The body with a ``currency`` sent at ``place``."""
    # Parts written once and used twice become parts of their own.
    changed: Json = json.loads(json.dumps(body))
    part: Any = changed
    for step in filter(None, place.split(".")):
        part = part[int(step) if step.isdigit() else step]
    part["currency"] = currency
    return changed


@pytest.mark.parametrize(("name", "place"), PLACES)
def test_only_a_currency_that_is_sent_changes_the_fingerprint(
    name: str, place: str
) -> None:
    """``null`` is the default, so sending it is the same body as leaving it out."""
    body = FULL_BODIES[name]

    assert posted(with_currency(body, place, None)) == posted(body)
    assert posted(with_currency(body, place, "USD")) != posted(body)


# A snapshot and a quote take no ``Idempotency-Key``. Their dumps keep their form too.
SNAPSHOT: Json = {
    "account_id": "0193a6c1-0000-7000-8000-00000000000b",
    "asset_id": "0193a6c1-0000-7000-8000-0000000000a1",
    "observed_on": "2026-10-31",
    "quantity": "275.00",
    "available": "270.00",
    "blocked": "5",
    "restricted": "0",
    "in_transit": "0",
    "purpose": "opening",
    "document_date": "2026-11-01",
    "source": "Statement of Bank A",
    "supersedes_id": "0193a6c1-0000-7000-8000-0000000000d1",
    "reason": "Wrong amount",
    "adopt_as_opening": True,
}
QUOTE: Json = {
    "asset_id": "0193a6c1-0000-7000-8000-0000000000a1",
    "quote_currency": "GEL",
    "quoted_on": "2026-10-31",
    "price": "2.70",
    "source": "Rate of Bank A",
}


@pytest.mark.parametrize(
    ("model", "body", "before"),
    [
        (
            SnapshotRequest,
            SNAPSHOT,
            "c5bfe9f593b40333d271b160a71ec6da81ce2ce3ce4a2434c54585587c65070e",
        ),
        (
            QuoteRequest,
            QUOTE,
            "000eea42e71c230af735364d3bfa9668a11099949f23e1a48f1ee6d33b71051c",
        ),
    ],
    ids=["snapshot", "quote"],
)
def test_a_snapshot_and_a_quote_keep_their_fingerprint_from_before_currencies(
    model: type[RequestModel], body: Json, before: str
) -> None:
    def fingerprinted(sent: Json) -> str:
        return fingerprint(model.model_validate(sent).model_dump(mode="json")).hex()

    assert fingerprinted(body) == before

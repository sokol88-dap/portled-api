"""An idempotency key's fingerprint of the request body (docs/accounting.md#idempotency)."""

from collections.abc import Mapping

from src.ledger.idempotency import fingerprint
from src.ledger.schemas import TransferRequest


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

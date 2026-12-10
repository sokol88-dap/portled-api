"""An idempotency key's fingerprint of the request body (docs/accounting.md#idempotency)."""

from src.ledger.idempotency import fingerprint


def test_the_order_of_keys_never_changes_the_fingerprint() -> None:
    sent = {"type": "cash_in", "fees": [{"quantity": "1", "account_id": "a"}]}
    reordered = {"fees": [{"account_id": "a", "quantity": "1"}], "type": "cash_in"}

    assert fingerprint(sent) == fingerprint(reordered)


def test_another_value_changes_the_fingerprint() -> None:
    assert fingerprint({"quantity": "1"}) != fingerprint({"quantity": "1.0"})

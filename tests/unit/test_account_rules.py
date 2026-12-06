"""Which institution an account can be given after it is opened
(docs/api.md#catalog-and-settings)."""

from uuid import UUID

import pytest

from src.catalog.core.accounts import may_record_institution
from src.common.ids import new_id

PROVIDER = new_id()
OTHER = new_id()


@pytest.mark.parametrize(
    ("kind", "current", "new", "allowed"),
    [
        ("pension", None, PROVIDER, True),
        ("pension", PROVIDER, PROVIDER, True),
        ("pension", PROVIDER, OTHER, False),
        ("wallet", None, PROVIDER, False),
        ("bank", PROVIDER, OTHER, False),
        ("bank", PROVIDER, PROVIDER, True),
    ],
    ids=[
        "pension-provider-becomes-known",
        "pension-provider-sent-again",
        "pension-provider-replaced",
        "wallet-given-an-institution",
        "bank-moved",
        "bank-institution-sent-again",
    ],
)
def test_only_an_unknown_pension_provider_is_recorded_later(
    kind: str, current: UUID | None, new: UUID, allowed: bool
) -> None:
    assert may_record_institution(kind, current, new) is allowed

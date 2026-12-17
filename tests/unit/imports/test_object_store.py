"""The S3 client's settings and the layout of the bucket, with no store."""

import pytest
from pydantic import SecretStr

from src.common.ids import OwnerId, new_id
from src.config import ObjectStoreSettings
from src.imports.object_store import original_key, owner_of, s3_client

SETTINGS = ObjectStoreSettings(
    endpoint_url="http://portled-objectstore:3900",
    region="garage",
    bucket="portled-originals",
    access_key_id="portled-api",
    secret_access_key=SecretStr("not-a-real-secret"),
)


def test_each_call_is_tried_twice_in_all() -> None:
    """The stubs don't declare the attribute botocore sets."""
    assert vars(s3_client(SETTINGS).meta.config)["retries"] == {
        "mode": "standard",
        "total_max_attempts": 2,
    }


def test_the_owner_of_an_original_is_read_from_its_key() -> None:
    owner = OwnerId(new_id())

    assert owner_of(original_key(owner, new_id())) == owner


@pytest.mark.parametrize(
    "key",
    [
        "capabilities/0193b0aa-0000-7000-8000-000000000000",
        "owners/not-an-id/originals/0193b0aa-0000-7000-8000-000000000000",
        "owners/0193b0aa-0000-7000-8000-000000000000/other/x",
        "owners/0193B0AA-0000-7000-8000-000000000000/originals/x",
    ],
    ids=["elsewhere", "not-an-owner-id", "not-an-original", "not-as-written"],
)
def test_a_key_that_is_not_an_originals_has_no_owner(key: str) -> None:
    assert owner_of(key) is None


def test_any_object_under_an_owners_originals_is_the_owners() -> None:
    """Whatever put it there: the sweep removes it if no file names it."""
    owner = OwnerId(new_id())

    assert owner_of(f"{original_key(owner, new_id())}/nested") == owner

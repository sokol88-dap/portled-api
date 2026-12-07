"""An owner's settings: currency preferences, the spending country and the consent
to cloud processing (docs/api.md#catalog-and-settings)."""

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from src.catalog import repository
from src.catalog.tables import owner_settings
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import IdentityProvider, MakeUser

SETTINGS = "/api/v1/settings"
# What a new owner gets. Cloud processing stays off until the owner turns it on
# (docs/security.md#llm-data-handling-and-prompt-injection).
DEFAULTS = {
    "display_currency": "USD",
    "goal_currency": "USD",
    "spending_currency": None,
    "spending_country": None,
    "allow_cloud_processing": False,
}


def ok(response: httpx2.Response) -> dict[str, object]:
    assert response.status_code == 200, response.text
    body: dict[str, object] = response.json()
    return body


def invalid_fields(response: httpx2.Response) -> tuple[int, list[dict[str, str]]]:
    fields: list[dict[str, str]] = response.json()["error"]["fields"]
    return response.status_code, fields


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def boris(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("boris")


def test_a_new_owner_has_the_default_settings(
    client: TestClient, alice: dict[str, str]
) -> None:
    assert ok(client.get(SETTINGS, headers=alice)) == DEFAULTS


@pytest.mark.parametrize(
    "change",
    [
        {"display_currency": "GEL"},
        {"goal_currency": "EUR"},
        {"spending_currency": "RUB"},
        {"spending_country": "GE"},
        {"allow_cloud_processing": True},
    ],
    ids=["display", "goal", "spending-currency", "spending-country", "cloud"],
)
def test_each_setting_changes_on_its_own(
    client: TestClient, alice: dict[str, str], change: dict[str, object]
) -> None:
    changed = ok(client.patch(SETTINGS, json=change, headers=alice))

    assert changed == {**DEFAULTS, **change}
    assert ok(client.get(SETTINGS, headers=alice)) == changed


def test_settings_last_across_sign_ins(
    client: TestClient, identity_provider: IdentityProvider
) -> None:
    ok(
        client.patch(
            SETTINGS,
            json={"display_currency": "GEL", "allow_cloud_processing": True},
            headers=identity_provider.bearer("alice"),
        )
    )

    signed_in_again = identity_provider.bearer("alice")

    assert ok(client.get(SETTINGS, headers=signed_in_again)) == {
        **DEFAULTS,
        "display_currency": "GEL",
        "allow_cloud_processing": True,
    }


def test_each_owner_has_settings_of_their_own(
    client: TestClient, alice: dict[str, str], boris: dict[str, str]
) -> None:
    ok(client.patch(SETTINGS, json={"display_currency": "CAD"}, headers=boris))

    ok(client.patch(SETTINGS, json={"display_currency": "GEL"}, headers=alice))

    assert ok(client.get(SETTINGS, headers=boris))["display_currency"] == "CAD"
    assert ok(client.get(SETTINGS, headers=alice))["display_currency"] == "GEL"


def test_every_unknown_code_is_named_and_nothing_changes(
    client: TestClient, alice: dict[str, str]
) -> None:
    change = {
        "display_currency": "ZZZ",
        "goal_currency": "EUR",
        "spending_currency": "YYY",
        "spending_country": "XX",
    }

    response = client.patch(SETTINGS, json=change, headers=alice)

    assert invalid_fields(response) == (
        422,
        [
            {"path": "display_currency", "reason": "unknown_currency"},
            {"path": "spending_currency", "reason": "unknown_currency"},
            {"path": "spending_country", "reason": "unknown_country"},
        ],
    )
    assert ok(client.get(SETTINGS, headers=alice)) == DEFAULTS


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"display_currency": "gel"}, "string_pattern_mismatch"),
        ({"display_currency": None}, "string_type"),
        ({"spending_country": None}, "string_type"),
        ({"allow_cloud_processing": "true"}, "bool_type"),
        ({"allow_cloud_processing": 1}, "bool_type"),
        ({"allow_cloud_processing": None}, "bool_type"),
        ({"report_currency": "GEL"}, "extra_forbidden"),
    ],
    ids=[
        "lower-case-code",
        "clear-display",
        "clear-country",
        "consent-as-text",
        "consent-as-number",
        "clear-consent",
        "unknown-setting",
    ],
)
def test_an_invalid_change_is_refused(
    client: TestClient,
    alice: dict[str, str],
    change: dict[str, object],
    field: str,
) -> None:
    response = client.patch(SETTINGS, json=change, headers=alice)

    status, fields = invalid_fields(response)
    assert status == 422
    assert fields == [{"path": next(iter(change)), "reason": field}]
    assert ok(client.get(SETTINGS, headers=alice)) == DEFAULTS


async def updated_at(uow: UnitOfWork, owner: OwnerId) -> datetime:
    async with uow.owner_transaction(owner) as session:
        changed: datetime = (
            await session.scalars(select(owner_settings.c.updated_at))
        ).one()
    return changed


async def test_a_change_records_when_it_was_made(
    client: TestClient, alice: dict[str, str], api_uow: UnitOfWork
) -> None:
    owner = OwnerId(UUID(str(ok(client.get("/api/v1/auth/me", headers=alice))["id"])))
    before = await updated_at(api_uow, owner)

    ok(client.patch(SETTINGS, json={"spending_country": "GE"}, headers=alice))

    assert await updated_at(api_uow, owner) > before


async def test_the_last_change_has_the_latest_time(
    api_uow: UnitOfWork, make_user: MakeUser
) -> None:
    """A transaction that starts first can change the settings last. Its change is
    still the latest, and its time is later than the one before it."""
    owner = await make_user("alice")
    async with api_uow.owner_transaction(owner) as started_first:
        async with api_uow.owner_transaction(owner) as started_second:
            await repository.update_owner_settings(
                started_second,
                owner,
                repository.SettingsChanges(goal_currency="EUR"),
            )
        earlier_change = await updated_at(api_uow, owner)
        await repository.update_owner_settings(
            started_first,
            owner,
            repository.SettingsChanges(display_currency="GEL"),
        )

    assert await updated_at(api_uow, owner) > earlier_change

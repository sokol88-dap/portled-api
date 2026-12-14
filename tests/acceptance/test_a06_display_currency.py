"""A06 (spec §8): changing the display currency."""

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from conftest import IdentityProvider

INSTITUTIONS = "/api/v1/institutions"
ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
SNAPSHOTS = "/api/v1/balance-snapshots"
QUOTES = "/api/v1/quotes"
POSITIONS = "/api/v1/positions"
SETTINGS = "/api/v1/settings"
SUMMARY = "/api/v1/portfolio/summary"
AS_OF = "2026-10-31"

type Json = dict[str, Any]


def created(response: httpx2.Response) -> Json:
    assert response.status_code == 201, response.text
    body: Json = response.json()
    return body


def changed(response: httpx2.Response) -> Json:
    assert response.status_code == 200, response.text
    body: Json = response.json()
    return body


@dataclass(frozen=True, slots=True)
class Alice:
    """Alice's 100 USD and 270 GEL at Bank A, her pension of unknown balance, and
    the quote of 31 October that values them."""

    current: str
    pension: str
    usd: str
    gel: str
    rub: str
    quote: Json


@pytest.fixture
def alice(client: TestClient, identity_provider: IdentityProvider) -> Alice:
    headers = identity_provider.bearer("alice")

    def post(path: str, body: Json) -> Json:
        return created(client.post(path, json=body, headers=headers))

    def fiat(code: str) -> str:
        [asset] = client.get(
            ASSETS, params={"identifier": code}, headers=headers
        ).json()
        asset_id: str = asset["id"]
        return asset_id

    bank = post(INSTITUTIONS, {"name": "Bank A", "type": "bank", "country": "GE"})
    current = post(
        ACCOUNTS,
        {
            "kind": "bank",
            "label": "Current",
            "tracking_mode": "ledger",
            "institution_id": bank["id"],
            "currencies": ["USD", "GEL"],
        },
    )["id"]
    pension = post(
        ACCOUNTS,
        {
            "kind": "pension",
            "label": "Pension",
            "tracking_mode": "snapshot",
            "currencies": ["RUB"],
        },
    )["id"]
    usd, gel, rub = fiat("USD"), fiat("GEL"), fiat("RUB")
    for asset_id, quantity in ((usd, "100"), (gel, "270")):
        post(
            SNAPSHOTS,
            {
                "account_id": current,
                "asset_id": asset_id,
                "observed_on": "2026-10-30",
                "quantity": quantity,
                "purpose": "opening",
                "source": "Bank A statement",
            },
        )
    quotes = [
        post(
            QUOTES,
            {
                "asset_id": usd,
                "quote_currency": "GEL",
                "quoted_on": quoted_on,
                "price": price,
                "source": "manual",
            },
        )
        for quoted_on, price in (("2026-10-31", "2.70"), ("2026-11-01", "2.75"))
    ]
    changed(client.patch(SETTINGS, json={"spending_currency": "RUB"}, headers=headers))
    return Alice(current, pension, usd, gel, rub, quotes[0])


@pytest.fixture
def boris(client: TestClient, identity_provider: IdentityProvider) -> dict[str, str]:
    headers = identity_provider.bearer("boris")
    changed(client.patch(SETTINGS, json={"display_currency": "CAD"}, headers=headers))
    return headers


def summary(
    client: TestClient, identity_provider: IdentityProvider, **params: str
) -> Json:
    """Alice's summary, with a token she has just signed in for."""
    response = client.get(
        SUMMARY,
        params={"as_of": AS_OF, **params},
        headers=identity_provider.bearer("alice"),
    )
    return changed(response)


def show_in_gel(client: TestClient, identity_provider: IdentityProvider) -> None:
    """Alice saves GEL as her display currency, then signs in again."""
    changed(
        client.patch(
            SETTINGS,
            json={"display_currency": "GEL"},
            headers=identity_provider.bearer("alice"),
        )
    )


def expected(alice: Alice, currency: str, total: str) -> Json:
    """The report the spec's example shows, with A06's IDs: the pension listed as
    unvalued, and the quote of 31 October, never the later one."""
    return {
        "as_of": AS_OF,
        "currency": currency,
        "known_total": total,
        "available_known_total": total,
        "coverage": "partial",
        "unvalued": [
            {
                "account_id": alice.pension,
                "operation_id": None,
                "asset_id": alice.rub,
                "reason": "unknown_quantity",
            }
        ],
        "quotes_used": [
            {
                "asset_id": alice.usd,
                "quote_currency": "GEL",
                "price": alice.quote["price"],
                "date": "2026-10-31",
                "source": "manual",
            }
        ],
    }


def test_before_the_change_the_default_report_is_200_usd(
    client: TestClient, identity_provider: IdentityProvider, alice: Alice
) -> None:
    report = summary(client, identity_provider)

    assert report == expected(alice, "USD", "200.00")
    assert Decimal(report["quotes_used"][0]["price"]) == Decimal("2.70")


def test_after_saving_gel_and_signing_in_again_the_default_is_540_gel(
    client: TestClient, identity_provider: IdentityProvider, alice: Alice
) -> None:
    show_in_gel(client, identity_provider)

    report = summary(client, identity_provider)

    assert report == expected(alice, "GEL", "540.00")


def test_the_one_off_override_is_200_usd_and_the_default_stays_gel(
    client: TestClient, identity_provider: IdentityProvider, alice: Alice
) -> None:
    show_in_gel(client, identity_provider)

    override = summary(client, identity_provider, currency="USD")
    default = summary(client, identity_provider)

    assert override == expected(alice, "USD", "200.00")
    assert default == expected(alice, "GEL", "540.00")


def test_the_balances_the_other_preferences_and_boris_are_unchanged(
    client: TestClient,
    identity_provider: IdentityProvider,
    alice: Alice,
    boris: dict[str, str],
) -> None:
    show_in_gel(client, identity_provider)
    summary(client, identity_provider, currency="USD")
    headers = identity_provider.bearer("alice")

    settings = changed(client.get(SETTINGS, headers=headers))
    positions = changed(
        client.get(
            POSITIONS,
            params={"as_of": AS_OF, "account_id": alice.current},
            headers=headers,
        )
    )["positions"]
    boris_settings = changed(client.get(SETTINGS, headers=boris))

    assert (
        settings["display_currency"],
        settings["goal_currency"],
        settings["spending_currency"],
    ) == ("GEL", "USD", "RUB")
    assert {
        position["asset_id"]: Decimal(position["quantity"]) for position in positions
    } == {alice.usd: Decimal(100), alice.gel: Decimal(270)}
    assert boris_settings["display_currency"] == "CAD"

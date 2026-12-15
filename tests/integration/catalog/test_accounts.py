"""An owner's accounts over HTTP."""

from typing import TYPE_CHECKING

import httpx2
import pytest
from fastapi.testclient import TestClient

from src.common.ids import new_id

if TYPE_CHECKING:
    from conftest import IdentityProvider

INSTITUTIONS = "/api/v1/institutions"
ACCOUNTS = "/api/v1/accounts"
ASSETS = "/api/v1/assets"
OPERATIONS = "/api/v1/operations"
WALLET = {"kind": "wallet", "label": "Hot wallet", "tracking_mode": "ledger"}
PENSION = {"kind": "pension", "label": "Pension", "tracking_mode": "snapshot"}


def created(response: httpx2.Response) -> dict[str, object]:
    assert response.status_code == 201, response.text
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


@pytest.fixture
def bank_a(client: TestClient, alice: dict[str, str]) -> str:
    body = {"name": "Bank A", "type": "bank", "country": "GE"}
    response = client.post(INSTITUTIONS, json=body, headers=alice)
    assert response.status_code == 201, response.text
    institution_id: str = response.json()["id"]
    return institution_id


@pytest.mark.parametrize("owner", ["alice", "boris"])
def test_each_owner_creates_and_closes_an_account(
    client: TestClient, identity_provider: IdentityProvider, owner: str
) -> None:
    headers = identity_provider.bearer(owner)
    account = created(client.post(ACCOUNTS, json=WALLET, headers=headers))

    closed = client.patch(
        f"{ACCOUNTS}/{account['id']}", json={"closed_on": "2026-11-30"}, headers=headers
    )

    assert account["status"] == "open"
    assert closed.status_code == 200
    assert closed.json() == {**account, "closed_on": "2026-11-30", "status": "closed"}
    assert client.get(f"{ACCOUNTS}/{account['id']}", headers=headers).json() == (
        closed.json()
    )


def test_boris_gets_404_for_alices_account(
    client: TestClient, alice: dict[str, str], boris: dict[str, str]
) -> None:
    account = created(client.post(ACCOUNTS, json=WALLET, headers=alice))

    response = client.get(f"{ACCOUNTS}/{account['id']}", headers=boris)

    assert response.status_code == 404
    assert response.json()["error"]["reason"] == "not_found"


def test_each_list_contains_only_its_owners_accounts(
    client: TestClient, alice: dict[str, str], boris: dict[str, str]
) -> None:
    alices = created(client.post(ACCOUNTS, json=WALLET, headers=alice))
    boriss = created(client.post(ACCOUNTS, json=PENSION, headers=boris))

    seen_by_alice = client.get(ACCOUNTS, headers=alice).json()
    seen_by_boris = client.get(ACCOUNTS, headers=boris).json()

    assert seen_by_alice == [alices]
    assert seen_by_boris == [boriss]


def test_an_account_records_what_the_owner_states(
    client: TestClient, alice: dict[str, str], bank_a: str
) -> None:
    body = {
        "kind": "term_deposit",
        "label": "Term deposit 41",
        "tracking_mode": "ledger",
        "institution_id": bank_a,
        "currencies": ["USD", "GEL"],
        "custody_country": "GE",
        "opened_on": "2026-10-02",
        "allow_negative": True,
    }

    account = created(client.post(ACCOUNTS, json=body, headers=alice))

    assert account == {
        **body,
        "id": account["id"],
        "currencies": ["GEL", "USD"],
        "closed_on": None,
        "status": "open",
        "terms": None,
    }


def test_a_pension_account_needs_no_institution_or_balance(
    client: TestClient, alice: dict[str, str]
) -> None:
    account = created(client.post(ACCOUNTS, json=PENSION, headers=alice))

    assert account == {
        **PENSION,
        "id": account["id"],
        "institution_id": None,
        "currencies": [],
        "custody_country": None,
        "opened_on": None,
        "closed_on": None,
        "allow_negative": False,
        "status": "open",
        "terms": None,
    }


@pytest.mark.parametrize("kind", ["bank", "term_deposit", "exchange", "brokerage"])
def test_an_account_held_at_an_institution_needs_one(
    client: TestClient, alice: dict[str, str], kind: str
) -> None:
    body = {"kind": kind, "label": "Account", "tracking_mode": "ledger"}

    response = client.post(ACCOUNTS, json=body, headers=alice)

    assert invalid_fields(response) == (
        422,
        [{"path": "institution_id", "reason": "missing"}],
    )
    assert client.get(ACCOUNTS, headers=alice).json() == []


def test_a_pension_provider_is_recorded_once_it_is_known(
    client: TestClient, alice: dict[str, str], bank_a: str
) -> None:
    account = created(client.post(ACCOUNTS, json=PENSION, headers=alice))

    response = client.patch(
        f"{ACCOUNTS}/{account['id']}", json={"institution_id": bank_a}, headers=alice
    )

    assert response.status_code == 200
    assert response.json() == {**account, "institution_id": bank_a}


def test_a_known_pension_provider_is_sent_again_without_a_change(
    client: TestClient, alice: dict[str, str], bank_a: str
) -> None:
    body = {**PENSION, "institution_id": bank_a}
    account = created(client.post(ACCOUNTS, json=body, headers=alice))

    response = client.patch(
        f"{ACCOUNTS}/{account['id']}", json={"institution_id": bank_a}, headers=alice
    )

    assert response.status_code == 200
    assert response.json() == account


@pytest.mark.parametrize(
    ("kind", "at_bank_a"),
    [("pension", True), ("bank", True), ("wallet", False)],
    ids=["known-pension-provider", "bank", "wallet"],
)
def test_no_other_account_changes_institution(
    client: TestClient, alice: dict[str, str], bank_a: str, kind: str, at_bank_a: bool
) -> None:
    body = {"kind": kind, "label": "Account", "tracking_mode": "ledger"}
    if at_bank_a:
        body["institution_id"] = bank_a
    account = created(client.post(ACCOUNTS, json=body, headers=alice))
    bank_c = {"name": "Bank C", "type": "bank", "country": "CA"}
    bank_c_id = created(client.post(INSTITUTIONS, json=bank_c, headers=alice))["id"]

    response = client.patch(
        f"{ACCOUNTS}/{account['id']}", json={"institution_id": bank_c_id}, headers=alice
    )

    assert invalid_fields(response) == (
        422,
        [{"path": "institution_id", "reason": "institution_change_forbidden"}],
    )
    assert client.get(f"{ACCOUNTS}/{account['id']}", headers=alice).json() == account


def cash_in(
    client: TestClient, headers: dict[str, str], account_id: object, booked_on: str
) -> httpx2.Response:
    coin = created(
        client.post(ASSETS, json={"class": "crypto", "name": "Coin C"}, headers=headers)
    )
    body = {
        "type": "cash_in",
        "account_id": account_id,
        "asset_id": coin["id"],
        "quantity": "1",
        "booked_on": booked_on,
    }
    return client.post(OPERATIONS, json=body, headers=headers)


def test_an_earlier_opening_day_takes_older_history(
    client: TestClient, alice: dict[str, str]
) -> None:
    """A mistaken opening day would otherwise refuse the older statements."""
    account = created(
        client.post(ACCOUNTS, json={**WALLET, "opened_on": "2026-10-02"}, headers=alice)
    )
    refused = cash_in(client, alice, account["id"], "2026-09-15")

    corrected = client.patch(
        f"{ACCOUNTS}/{account['id']}", json={"opened_on": "2026-09-01"}, headers=alice
    )

    assert refused.status_code == 422
    assert corrected.status_code == 200
    assert corrected.json() == {**account, "opened_on": "2026-09-01"}
    assert cash_in(client, alice, account["id"], "2026-09-15").status_code == 201


def test_the_opening_day_can_move_up_to_the_first_posted_leg(
    client: TestClient, alice: dict[str, str]
) -> None:
    account = created(
        client.post(ACCOUNTS, json={**WALLET, "opened_on": "2026-10-02"}, headers=alice)
    )
    assert cash_in(client, alice, account["id"], "2026-10-05").status_code == 201
    path = f"{ACCOUNTS}/{account['id']}"

    past_the_leg = client.patch(path, json={"opened_on": "2026-10-06"}, headers=alice)
    on_the_leg = client.patch(path, json={"opened_on": "2026-10-05"}, headers=alice)

    assert invalid_fields(past_the_leg) == (
        422,
        [{"path": "opened_on", "reason": "legs_before_opening"}],
    )
    assert on_the_leg.status_code == 200
    assert on_the_leg.json()["opened_on"] == "2026-10-05"


def test_an_account_closes_no_earlier_than_its_last_posted_leg(
    client: TestClient, alice: dict[str, str]
) -> None:
    """The leg would otherwise fall after the day the account closed."""
    account = created(
        client.post(ACCOUNTS, json={**WALLET, "opened_on": "2026-10-02"}, headers=alice)
    )
    assert cash_in(client, alice, account["id"], "2026-10-05").status_code == 201
    path = f"{ACCOUNTS}/{account['id']}"

    before_the_leg = client.patch(path, json={"closed_on": "2026-10-04"}, headers=alice)
    on_the_leg = client.patch(path, json={"closed_on": "2026-10-05"}, headers=alice)
    earlier_again = client.patch(path, json={"closed_on": "2026-10-04"}, headers=alice)

    assert invalid_fields(before_the_leg) == (
        422,
        [{"path": "closed_on", "reason": "legs_after_closing"}],
    )
    assert on_the_leg.status_code == 200, on_the_leg.text
    assert invalid_fields(earlier_again) == (
        422,
        [{"path": "closed_on", "reason": "legs_after_closing"}],
    )
    assert client.get(path, headers=alice).json()["closed_on"] == "2026-10-05"


def test_a_closing_before_the_opening_day_is_named_so_whatever_was_posted(
    client: TestClient, alice: dict[str, str]
) -> None:
    """Every leg falls on or after the opening day, so it would also fall after
    such a closing day: the opening day is the mistake to name."""
    account = created(
        client.post(ACCOUNTS, json={**WALLET, "opened_on": "2026-10-02"}, headers=alice)
    )
    assert cash_in(client, alice, account["id"], "2026-10-05").status_code == 201

    response = client.patch(
        f"{ACCOUNTS}/{account['id']}", json={"closed_on": "2026-10-01"}, headers=alice
    )

    assert invalid_fields(response) == (
        422,
        [{"path": "closed_on", "reason": "closed_before_opened"}],
    )


def test_the_opening_day_cannot_move_past_the_closing_day(
    client: TestClient, alice: dict[str, str]
) -> None:
    account = created(
        client.post(ACCOUNTS, json={**WALLET, "opened_on": "2026-10-02"}, headers=alice)
    )
    path = f"{ACCOUNTS}/{account['id']}"
    closed = client.patch(path, json={"closed_on": "2026-10-31"}, headers=alice).json()

    response = client.patch(path, json={"opened_on": "2026-11-01"}, headers=alice)

    assert invalid_fields(response) == (
        422,
        [{"path": "opened_on", "reason": "closed_before_opened"}],
    )
    assert client.get(path, headers=alice).json() == closed


@pytest.mark.parametrize(
    "closed_on", ["2026-10-02", "2026-11-30"], ids=["same-day", "later"]
)
def test_an_account_closes_on_or_after_the_day_it_opened(
    client: TestClient, alice: dict[str, str], closed_on: str
) -> None:
    account = created(
        client.post(ACCOUNTS, json={**WALLET, "opened_on": "2026-10-02"}, headers=alice)
    )

    response = client.patch(
        f"{ACCOUNTS}/{account['id']}", json={"closed_on": closed_on}, headers=alice
    )

    assert response.status_code == 200
    assert response.json()["closed_on"] == closed_on


def test_an_account_cannot_close_before_it_opened(
    client: TestClient, alice: dict[str, str]
) -> None:
    account = created(
        client.post(ACCOUNTS, json={**WALLET, "opened_on": "2026-10-02"}, headers=alice)
    )

    response = client.patch(
        f"{ACCOUNTS}/{account['id']}", json={"closed_on": "2026-10-01"}, headers=alice
    )

    assert invalid_fields(response) == (
        422,
        [{"path": "closed_on", "reason": "closed_before_opened"}],
    )
    assert client.get(f"{ACCOUNTS}/{account['id']}", headers=alice).json() == account


@pytest.mark.parametrize(
    ("as_of", "status"),
    [("2026-11-29", "open"), ("2026-11-30", "closed"), ("2027-01-01", "closed")],
    ids=["day-before-closing", "closing-day", "later"],
)
def test_an_account_is_shown_with_its_status_on_the_day_asked_for(
    client: TestClient, alice: dict[str, str], as_of: str, status: str
) -> None:
    account = created(client.post(ACCOUNTS, json=WALLET, headers=alice))
    client.patch(
        f"{ACCOUNTS}/{account['id']}", json={"closed_on": "2026-11-30"}, headers=alice
    )

    response = client.get(
        f"{ACCOUNTS}/{account['id']}", params={"as_of": as_of}, headers=alice
    )

    assert response.status_code == 200
    assert response.json()["status"] == status


def test_an_account_that_closes_later_is_open_until_then(
    client: TestClient, alice: dict[str, str]
) -> None:
    """The tests' day is 1 December 2026."""
    account = created(client.post(ACCOUNTS, json=WALLET, headers=alice))

    closing = client.patch(
        f"{ACCOUNTS}/{account['id']}", json={"closed_on": "2026-12-31"}, headers=alice
    )

    assert closing.json()["status"] == "open"
    listed = {
        status: [
            found["id"]
            for found in client.get(
                ACCOUNTS, params={"status": status}, headers=alice
            ).json()
        ]
        for status in ("open", "closed")
    }
    assert listed == {"open": [account["id"]], "closed": []}


def test_renaming_an_account_changes_only_its_label(
    client: TestClient, alice: dict[str, str]
) -> None:
    account = created(client.post(ACCOUNTS, json=WALLET, headers=alice))

    response = client.patch(
        f"{ACCOUNTS}/{account['id']}", json={"label": "Cold wallet"}, headers=alice
    )

    assert response.status_code == 200
    assert response.json() == {**account, "label": "Cold wallet"}
    assert client.get(ACCOUNTS, headers=alice).json() == [response.json()]


def test_a_repeated_currency_is_kept_once(
    client: TestClient, alice: dict[str, str]
) -> None:
    body = {**WALLET, "currencies": ["USD", "USD"]}

    account = created(client.post(ACCOUNTS, json=body, headers=alice))

    assert account["currencies"] == ["USD"]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ({}, ["Deposit", "Brokerage", "Wallet"]),
        ({"kind": "wallet"}, ["Wallet"]),
        ({"status": "open"}, ["Deposit", "Wallet"]),
        ({"status": "closed"}, ["Brokerage"]),
        ({"institution_id": "{bank_a}"}, ["Deposit", "Brokerage"]),
        ({"institution_id": "{bank_a}", "status": "open"}, ["Deposit"]),
    ],
    ids=["all", "kind", "open", "closed", "institution", "institution-and-status"],
)
def test_the_list_filters_by_institution_kind_and_status(
    client: TestClient,
    alice: dict[str, str],
    bank_a: str,
    query: dict[str, str],
    expected: list[str],
) -> None:
    at_bank_a = {"tracking_mode": "ledger", "institution_id": bank_a}
    deposit = {**at_bank_a, "kind": "term_deposit", "label": "Deposit"}
    created(client.post(ACCOUNTS, json=deposit, headers=alice))
    brokerage = {**at_bank_a, "kind": "brokerage", "label": "Brokerage"}
    brokerage_id = created(client.post(ACCOUNTS, json=brokerage, headers=alice))["id"]
    client.patch(
        f"{ACCOUNTS}/{brokerage_id}", json={"closed_on": "2026-11-30"}, headers=alice
    )
    created(client.post(ACCOUNTS, json={**WALLET, "label": "Wallet"}, headers=alice))
    params = {name: value.format(bank_a=bank_a) for name, value in query.items()}

    response = client.get(ACCOUNTS, params=params, headers=alice)

    assert response.status_code == 200
    assert [account["label"] for account in response.json()] == expected


def test_an_unknown_filter_is_refused(
    client: TestClient, alice: dict[str, str]
) -> None:
    created(client.post(ACCOUNTS, json=WALLET, headers=alice))

    response = client.get(ACCOUNTS, params={"stats": "closed"}, headers=alice)

    assert invalid_fields(response) == (
        422,
        [{"path": "stats", "reason": "extra_forbidden"}],
    )


def test_each_unknown_currency_is_named_by_its_place_in_the_list(
    client: TestClient, alice: dict[str, str]
) -> None:
    body = {**WALLET, "currencies": ["ZZZ", "USD", "YYY"]}

    response = client.post(ACCOUNTS, json=body, headers=alice)

    assert invalid_fields(response) == (
        422,
        [
            {"path": "currencies.0", "reason": "unknown_currency"},
            {"path": "currencies.2", "reason": "unknown_currency"},
        ],
    )


def test_the_currencies_are_published_as_a_list(client: TestClient) -> None:
    """A currency sent twice is held once, so the list may repeat one."""
    schemas = client.get("/openapi.json").json()["components"]["schemas"]

    assert schemas["NewAccount"]["properties"]["currencies"] == {
        "type": "array",
        "items": {"type": "string", "pattern": "^[A-Z]{3}$"},
        "title": "Currencies",
    }


@pytest.mark.parametrize(
    ("body", "field"),
    [
        (
            {**WALLET, "currencies": ["USD", "ZZZ"]},
            {"path": "currencies.1", "reason": "unknown_currency"},
        ),
        (
            {**WALLET, "custody_country": "XX"},
            {"path": "custody_country", "reason": "unknown_country"},
        ),
        (
            {**WALLET, "opened_on": "2026-02-30"},
            {"path": "opened_on", "reason": "invalid_date"},
        ),
        ({**WALLET, "kind": "savings"}, {"path": "kind", "reason": "literal_error"}),
        (
            {**WALLET, "tracking_mode": "manual"},
            {"path": "tracking_mode", "reason": "literal_error"},
        ),
        ({**WALLET, "label": ""}, {"path": "label", "reason": "string_too_short"}),
        (
            {**WALLET, "label": "Hot\u0000wallet"},
            {"path": "label", "reason": "string_pattern_mismatch"},
        ),
        (
            {"kind": "wallet", "label": "Hot wallet"},
            {"path": "tracking_mode", "reason": "missing"},
        ),
        (
            {**WALLET, "closed_on": "2026-11-30"},
            {"path": "closed_on", "reason": "extra_forbidden"},
        ),
    ],
    ids=[
        "unknown-currency",
        "unknown-custody-country",
        "impossible-date",
        "unknown-kind",
        "unknown-tracking-mode",
        "empty-label",
        "nul-in-label",
        "no-tracking-mode",
        "closed-at-creation",
    ],
)
def test_an_invalid_account_is_refused(
    client: TestClient,
    alice: dict[str, str],
    body: dict[str, object],
    field: dict[str, str],
) -> None:
    response = client.post(ACCOUNTS, json=body, headers=alice)

    assert invalid_fields(response) == (422, [field])


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"closed_on": None}, "closed_on"),
        ({"opened_on": None}, "opened_on"),
        ({"label": None}, "label"),
        ({"institution_id": None}, "institution_id"),
        ({"kind": "bank"}, "kind"),
        ({"terms": None}, "terms"),
    ],
    ids=[
        "reopen",
        "clear-opening-date",
        "clear-label",
        "clear-institution",
        "change-kind",
        "clear-terms",
    ],
)
def test_a_change_is_limited_to_label_dates_institution_and_terms(
    client: TestClient, alice: dict[str, str], change: dict[str, object], field: str
) -> None:
    account = created(client.post(ACCOUNTS, json=WALLET, headers=alice))

    response = client.patch(f"{ACCOUNTS}/{account['id']}", json=change, headers=alice)

    status, fields = invalid_fields(response)
    assert status == 422
    assert [error["path"] for error in fields] == [field]


def test_an_account_at_an_institution_that_does_not_exist_gets_404(
    client: TestClient, alice: dict[str, str]
) -> None:
    body = {**WALLET, "institution_id": str(new_id())}

    response = client.post(ACCOUNTS, json=body, headers=alice)

    assert response.status_code == 404
    assert response.json()["error"]["reason"] == "not_found"


def test_a_change_to_an_institution_that_does_not_exist_gets_404(
    client: TestClient, alice: dict[str, str]
) -> None:
    account = created(client.post(ACCOUNTS, json=PENSION, headers=alice))

    response = client.patch(
        f"{ACCOUNTS}/{account['id']}",
        json={"institution_id": str(new_id())},
        headers=alice,
    )

    assert response.status_code == 404
    assert response.json()["error"]["reason"] == "not_found"
    assert client.get(f"{ACCOUNTS}/{account['id']}", headers=alice).json() == account


@pytest.mark.parametrize("method", ["GET", "PATCH"])
def test_an_account_that_does_not_exist_gets_404(
    client: TestClient, alice: dict[str, str], method: str
) -> None:
    response = client.request(method, f"{ACCOUNTS}/{new_id()}", json={}, headers=alice)

    assert response.status_code == 404
    assert response.json()["error"]["reason"] == "not_found"

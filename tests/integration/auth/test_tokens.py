"""Personal API tokens: issuing, listing and revoking them, and Bearer
authentication (docs/security.md#personal-api-tokens,
docs/security.md#identity-resolution, docs/api.md#sign-in-tokens-and-pages)."""

import hashlib
import logging
import re
import secrets
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import httpx2
import pytest
from sqlalchemy import select

from src.auth import repository
from src.auth.repository import NewToken
from src.auth.service import disable_user
from src.auth.tables import api_tokens
from src.common.clock import FixedClock
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import Browser, Credentials, MakeCredentials, OpenBrowser

ME = "/api/v1/auth/me"
TOKENS = "/api/v1/auth/tokens"
LOGOUT = "/api/v1/auth/logout"
TOKEN_FORMAT = re.compile(r"plt_[A-Za-z0-9_-]{43}")
# A token in the right format that was never issued.
UNKNOWN_TOKEN = f"plt_{'A' * 43}"
UNKNOWN_ID = "01930000-0000-7000-8000-000000000000"
# A body cut off in the middle, which no JSON parser accepts.
MALFORMED_JSON = '{"name": '

type IssuedToken = dict[str, str]


@pytest.fixture
def alice(make_credentials: MakeCredentials) -> Credentials:
    return make_credentials("alice")


@pytest.fixture
def signed_in(browser: Browser, alice: Credentials) -> Browser:
    """``browser``, signed in as Alice at the clock's start."""
    browser.sign_in(alice.login, alice.password)
    return browser


@pytest.fixture
def script(open_browser: OpenBrowser) -> Browser:
    """A client that never signs in. It sends only the Bearer tokens it is given."""
    return open_browser()


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def reason(response: httpx2.Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["reason"]


def field_errors(response: httpx2.Response) -> list[dict[str, str]]:
    assert reason(response) == (422, "validation_error")
    fields: list[dict[str, str]] = response.json()["error"]["fields"]
    return fields


def issue(browser: Browser, name: str = "laptop", **fields: str) -> IssuedToken:
    response = browser.issue_token({"name": name, **fields})
    assert response.status_code == 201, response.text
    issued: IssuedToken = response.json()
    return issued


def timestamp(value: datetime) -> str:
    """``value`` as the API writes it: RFC 3339 in UTC."""
    return value.isoformat().replace("+00:00", "Z")


def listed(browser: Browser) -> dict[str, dict[str, object]]:
    """The tokens ``GET /auth/tokens`` lists, by ID."""
    response = browser.client.get(TOKENS)
    assert response.status_code == 200, response.text
    return {token["id"]: token for token in response.json()}


# Issuing


def test_issuing_returns_201_with_the_secret_and_no_cache(signed_in: Browser) -> None:
    response = signed_in.issue_token({"name": "laptop"})

    body = response.json()
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    assert set(body) == {"id", "name", "expires_at", "token"}
    assert body["name"] == "laptop"
    assert TOKEN_FORMAT.fullmatch(body["token"])


def test_each_token_has_a_secret_of_its_own(signed_in: Browser) -> None:
    secrets = {issue(signed_in)["token"] for _ in range(3)}

    assert len(secrets) == 3


def test_without_expires_at_a_token_lasts_90_days(
    signed_in: Browser, clock: FixedClock
) -> None:
    token = issue(signed_in)

    assert token["expires_at"] == timestamp(clock.now() + timedelta(days=90))


def test_expires_at_is_given_back_in_utc(signed_in: Browser) -> None:
    token = issue(signed_in, expires_at="2027-01-01T12:00:00+07:00")

    assert token["expires_at"] == "2027-01-01T05:00:00Z"


def test_a_token_may_last_365_days(signed_in: Browser, clock: FixedClock) -> None:
    expires_at = clock.now() + timedelta(days=365)

    token = issue(signed_in, expires_at=expires_at.isoformat())

    assert token["expires_at"] == timestamp(expires_at)


@pytest.mark.parametrize(
    "from_now",
    [timedelta(seconds=-1), timedelta(0), timedelta(days=365, seconds=1)],
    ids=["past", "now", "beyond-365-days"],
)
def test_an_expires_at_out_of_range_gets_422(
    signed_in: Browser, clock: FixedClock, from_now: timedelta
) -> None:
    expires_at = (clock.now() + from_now).isoformat()

    response = signed_in.issue_token({"name": "laptop", "expires_at": expires_at})

    assert field_errors(response) == [
        {"path": "expires_at", "reason": "expires_at_out_of_range"}
    ]


@pytest.mark.parametrize(
    "expires_at",
    ["9999-12-31T23:59:59-05:00", "0001-01-01T00:00:00+05:00"],
    ids=["year-9999", "year-1"],
)
def test_an_expires_at_at_either_end_of_the_calendar_gets_422(
    signed_in: Browser, expires_at: str
) -> None:
    # Either one, moved to UTC, falls outside the years a datetime can hold.
    response = signed_in.issue_token({"name": "laptop", "expires_at": expires_at})

    assert field_errors(response) == [
        {"path": "expires_at", "reason": "expires_at_out_of_range"}
    ]


@pytest.mark.parametrize(
    "expires_at",
    [1800000000, "1800000000", "2027-01-15", "2027-01-15 08:00:00Z"],
    ids=["unix-number", "unix-string", "date-only", "space-separator"],
)
def test_an_expires_at_that_is_not_an_rfc_3339_timestamp_gets_422(
    signed_in: Browser, expires_at: object
) -> None:
    response = signed_in.issue_token({"name": "laptop", "expires_at": expires_at})

    assert field_errors(response) == [
        {"path": "expires_at", "reason": "invalid_timestamp"}
    ]


def test_an_expires_at_without_a_time_zone_gets_422(signed_in: Browser) -> None:
    response = signed_in.issue_token(
        {"name": "laptop", "expires_at": "2027-01-01T12:00:00"}
    )

    assert field_errors(response) == [
        {"path": "expires_at", "reason": "timezone_aware"}
    ]


@pytest.mark.parametrize(
    "body, problem",
    [
        ({}, "missing"),
        ({"name": ""}, "string_too_short"),
        ({"name": "   "}, "string_too_short"),
        ({"name": "x" * 101}, "string_too_long"),
        # PostgreSQL text can't hold NUL, so it must never reach an insert.
        ({"name": "work\x00phone"}, "string_pattern_mismatch"),
    ],
    ids=["missing", "empty", "blank", "too-long", "nul"],
)
def test_a_token_needs_a_name_of_1_to_100_characters(
    signed_in: Browser, body: dict[str, str], problem: str
) -> None:
    response = signed_in.issue_token(body)

    assert field_errors(response) == [{"path": "name", "reason": problem}]


def test_the_name_is_trimmed(signed_in: Browser) -> None:
    token = issue(signed_in, name="  laptop  ")

    assert token["name"] == "laptop"


def test_an_unknown_field_gets_422(signed_in: Browser) -> None:
    response = signed_in.issue_token({"name": "laptop", "scope": "all"})

    assert field_errors(response) == [{"path": "scope", "reason": "extra_forbidden"}]


def post_malformed_json(
    browser: Browser, headers: Mapping[str, str]
) -> httpx2.Response:
    return browser.client.post(
        TOKENS,
        content=MALFORMED_JSON,
        headers={"Content-Type": "application/json", **headers},
    )


def test_the_credentials_are_checked_before_the_body_is_parsed(
    signed_in: Browser, script: Browser
) -> None:
    token = issue(signed_in)["token"]

    responses = [
        post_malformed_json(script, {}),
        post_malformed_json(script, bearer(UNKNOWN_TOKEN)),
        post_malformed_json(script, bearer(token)),
        post_malformed_json(signed_in, {}),
    ]

    assert [reason(response) for response in responses] == [
        (401, "not_authenticated"),
        (401, "invalid_token"),
        (403, "session_required"),
        (403, "csrf_invalid"),
    ]


def test_a_malformed_body_from_a_signed_in_session_gets_422(
    signed_in: Browser,
) -> None:
    response = post_malformed_json(signed_in, {"X-CSRF-Token": signed_in.form_token()})

    assert field_errors(response) == [{"path": "", "reason": "json_invalid"}]


def test_only_the_digest_of_the_secret_is_stored(
    signed_in: Browser, alice: Credentials, api_uow: UnitOfWork
) -> None:
    token = issue(signed_in)

    with api_uow.owner_transaction(alice.owner_id) as session:
        row = session.execute(select(api_tokens)).one()

    assert row.secret_digest == hashlib.sha256(token["token"].encode()).digest()
    assert token["token"].removeprefix("plt_") not in repr(tuple(row))


# Listing


def test_the_list_shows_each_token_without_its_secret(
    signed_in: Browser, clock: FixedClock
) -> None:
    token = issue(signed_in)

    tokens = signed_in.client.get(TOKENS).json()

    assert tokens == [
        {
            "id": token["id"],
            "name": "laptop",
            "created_at": timestamp(clock.now()),
            "expires_at": token["expires_at"],
            "revoked_at": None,
            "last_used_at": None,
            "status": "active",
        }
    ]


def test_the_list_is_never_cached(signed_in: Browser) -> None:
    # The list depends on the cookie, so a shared cache would otherwise hand one
    # owner's tokens to another.
    response = signed_in.client.get(TOKENS)

    assert response.headers["cache-control"] == "no-store"


def test_the_list_says_which_tokens_are_revoked_or_expired(
    signed_in: Browser, clock: FixedClock
) -> None:
    expiring = issue(
        signed_in, expires_at=(clock.now() + timedelta(minutes=20)).isoformat()
    )
    revoked = issue(signed_in)
    active = issue(signed_in)
    signed_in.revoke_token(revoked["id"])

    clock.advance(timedelta(minutes=20))
    tokens = listed(signed_in)

    assert {token_id: token["status"] for token_id, token in tokens.items()} == {
        expiring["id"]: "expired",
        revoked["id"]: "revoked",
        active["id"]: "active",
    }


def test_the_list_is_ordered_by_creation_time_before_id(
    signed_in: Browser, alice: Credentials, api_uow: UnitOfWork, clock: FixedClock
) -> None:
    """An ID made later can belong to a token created earlier: another process
    makes its own IDs, and a request takes its time before it makes the ID."""

    def stored(name: str, created_at: datetime) -> str:
        new = NewToken(
            owner_id=alice.owner_id,
            name=name,
            secret_digest=secrets.token_bytes(32),
            created_at=created_at,
            expires_at=created_at + timedelta(days=1),
        )
        with api_uow.owner_transaction(alice.owner_id) as session:
            return str(repository.insert_token(session, new))

    created_later = stored("later", clock.now() + timedelta(minutes=1))
    created_earlier = stored("earlier", clock.now())

    assert created_later < created_earlier
    assert list(listed(signed_in)) == [created_earlier, created_later]


def test_the_list_holds_only_the_owners_tokens(
    signed_in: Browser,
    open_browser: OpenBrowser,
    make_credentials: MakeCredentials,
) -> None:
    alices = issue(signed_in)
    boris = make_credentials("boris")
    boris_browser = open_browser()
    boris_browser.sign_in(boris.login, boris.password)
    issue(boris_browser)

    assert list(listed(signed_in)) == [alices["id"]]


def test_last_used_at_is_written_at_most_once_every_5_minutes(
    signed_in: Browser, script: Browser, clock: FixedClock
) -> None:
    token = issue(signed_in)
    used_at: list[object] = []

    for wait in (timedelta(0), timedelta(minutes=4), timedelta(minutes=1)):
        clock.advance(wait)
        script.client.get(ME, headers=bearer(token["token"]))
        used_at.append(listed(signed_in)[token["id"]]["last_used_at"])

    first_use = clock.now() - timedelta(minutes=5)
    assert used_at == [
        timestamp(first_use),
        timestamp(first_use),
        timestamp(clock.now()),
    ]


# Revoking


def test_a_revoked_token_gets_401_at_its_very_next_request(
    signed_in: Browser, script: Browser
) -> None:
    token = issue(signed_in)
    before = script.client.get(ME, headers=bearer(token["token"]))

    revocation = signed_in.revoke_token(token["id"])
    after = script.client.get(ME, headers=bearer(token["token"]))

    assert (before.status_code, revocation.status_code) == (200, 204)
    assert reason(after) == (401, "invalid_token")


def test_revoking_twice_keeps_the_first_time(
    signed_in: Browser, clock: FixedClock
) -> None:
    token = issue(signed_in)
    signed_in.revoke_token(token["id"])
    revoked_at = timestamp(clock.now())

    clock.advance(timedelta(minutes=1))
    again = signed_in.revoke_token(token["id"])

    assert again.status_code == 204
    assert listed(signed_in)[token["id"]]["revoked_at"] == revoked_at


def test_revoking_another_owners_token_gets_404_and_leaves_it_working(
    signed_in: Browser,
    script: Browser,
    open_browser: OpenBrowser,
    make_credentials: MakeCredentials,
) -> None:
    boris = make_credentials("boris")
    boris_browser = open_browser()
    boris_browser.sign_in(boris.login, boris.password)
    boris_token = issue(boris_browser)

    response = signed_in.revoke_token(boris_token["id"])

    assert reason(response) == (404, "not_found")
    assert script.client.get(ME, headers=bearer(boris_token["token"])).json() == {
        "id": str(boris.owner_id),
        "login": boris.login,
    }


def test_revoking_an_unknown_token_gets_404(signed_in: Browser) -> None:
    assert reason(signed_in.revoke_token(UNKNOWN_ID)) == (404, "not_found")


# Bearer authentication


def test_me_with_a_token_gives_the_owner_and_no_csrf_token(
    signed_in: Browser, script: Browser, alice: Credentials
) -> None:
    token = issue(signed_in)

    response = script.client.get(ME, headers=bearer(token["token"]))

    assert (response.status_code, response.json()) == (
        200,
        {"id": str(alice.owner_id), "login": alice.login},
    )
    assert response.headers["cache-control"] == "no-store"


def test_the_bearer_scheme_is_matched_without_regard_to_case(
    signed_in: Browser, script: Browser
) -> None:
    token = issue(signed_in)

    response = script.client.get(
        ME, headers={"Authorization": f"bearer {token['token']}"}
    )

    assert response.status_code == 200


@pytest.mark.parametrize(
    "authorization",
    [f"Bearer {UNKNOWN_TOKEN}", "Bearer ", "Bearer not-a-token", "Basic YTpi", ""],
    ids=["unknown", "empty-token", "malformed", "basic", "empty-header"],
)
def test_an_authorization_header_without_a_valid_token_gets_401(
    script: Browser, authorization: str
) -> None:
    response = script.client.get(ME, headers={"Authorization": authorization})

    assert reason(response) == (401, "invalid_token")
    assert response.headers["www-authenticate"] == 'Bearer error="invalid_token"'


def test_me_without_credentials_challenges_for_a_bearer_token(
    script: Browser,
) -> None:
    response = script.client.get(ME)

    assert reason(response) == (401, "not_authenticated")
    assert response.headers["www-authenticate"] == "Bearer"


def test_a_session_only_endpoint_sends_no_bearer_challenge(script: Browser) -> None:
    # A Bearer token can't open it, so no challenge applies.
    response = script.client.get(TOKENS)

    assert reason(response) == (401, "not_authenticated")
    assert "www-authenticate" not in response.headers


@pytest.mark.parametrize(
    "method, path",
    [("GET", ME), ("GET", TOKENS), ("POST", LOGOUT)],
    ids=["me", "list-tokens", "logout"],
)
def test_an_invalid_token_gets_401_even_with_a_valid_cookie(
    signed_in: Browser, method: str, path: str
) -> None:
    headers = {**bearer(UNKNOWN_TOKEN), "X-CSRF-Token": signed_in.form_token()}

    response = signed_in.client.request(method, path, headers=headers)

    assert reason(response) == (401, "invalid_token")
    assert signed_in.client.get(ME).status_code == 200


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", TOKENS),
        ("POST", TOKENS),
        ("DELETE", f"{TOKENS}/{UNKNOWN_ID}"),
        ("POST", LOGOUT),
    ],
    ids=["list-tokens", "issue-token", "revoke-token", "logout"],
)
@pytest.mark.parametrize("with_cookie", [False, True], ids=["token", "token+cookie"])
def test_a_valid_token_on_a_session_only_endpoint_gets_403(
    signed_in: Browser,
    script: Browser,
    method: str,
    path: str,
    with_cookie: bool,
) -> None:
    token = issue(signed_in)
    client = signed_in if with_cookie else script
    headers = {**bearer(token["token"]), "X-CSRF-Token": signed_in.form_token()}

    response = client.client.request(
        method, path, headers=headers, json={"name": "by token"}
    )

    assert reason(response) == (403, "session_required")
    assert signed_in.client.get(ME).status_code == 200
    assert list(listed(signed_in)) == [token["id"]]


def test_a_disabled_users_tokens_get_401(
    signed_in: Browser, script: Browser, alice: Credentials, api_uow: UnitOfWork
) -> None:
    token = issue(signed_in)

    disable_user(api_uow, alice.login)

    assert reason(script.client.get(ME, headers=bearer(token["token"]))) == (
        401,
        "invalid_token",
    )


def test_a_token_secret_is_never_logged(
    signed_in: Browser, script: Browser, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    token = issue(signed_in)["token"]
    script.client.get(ME, headers=bearer(token))
    signed_in.client.get(TOKENS)

    secret = token.removeprefix("plt_")
    assert all(
        secret not in record.getMessage() and secret not in repr(vars(record))
        for record in caplog.records
    )


# Session callers


def test_me_gives_a_session_caller_its_csrf_token(signed_in: Browser) -> None:
    me = signed_in.client.get(ME).json()

    assert me["csrf_token"] == signed_in.form_token()

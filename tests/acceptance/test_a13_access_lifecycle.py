"""A13: the access lifecycle (spec §8).

Alice signs in through the form and issues two tokens. Then come a cookie
mutation without CSRF, a token request sent with a Bearer token, an invalid
login, sign-out, revocation of one token from a new session and an expired
token.

The protected resource is ``GET /auth/me`` for now. Step 2.11 adds
``GET /positions``, where each credential must reach only its owner's portfolio.
"""

from datetime import timedelta
from typing import TYPE_CHECKING

import httpx2
import pytest

from src.auth.service import disable_user
from src.common.clock import FixedClock
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import Browser, Credentials, MakeCredentials, OpenBrowser

ME = "/api/v1/auth/me"
TOKENS = "/api/v1/auth/tokens"
SESSION_COOKIE = "__Host-portled_session"

# The JSON body of 201 from POST /auth/tokens: id, name, expires_at and token.
type IssuedToken = dict[str, str]


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def reason(response: httpx2.Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["reason"]


@pytest.fixture
def alice(make_credentials: MakeCredentials) -> Credentials:
    return make_credentials("alice")


@pytest.fixture
def alices_browser(browser: Browser, alice: Credentials) -> Browser:
    """Alice, signed in through the form."""
    assert browser.sign_in(alice.login, alice.password).status_code == 303
    return browser


@pytest.fixture
def alices_tokens(alices_browser: Browser) -> list[IssuedToken]:
    """Two tokens Alice issued from her session."""
    responses = [
        alices_browser.issue_token({"name": name}) for name in ("laptop", "server")
    ]
    assert [response.status_code for response in responses] == [201, 201]
    return [response.json() for response in responses]


@pytest.fixture
def script(open_browser: OpenBrowser) -> Browser:
    """A client that never signs in. It sends only the Bearer tokens it is given."""
    return open_browser()


def test_the_session_and_both_tokens_reach_only_their_owner(
    alices_browser: Browser,
    alice: Credentials,
    alices_tokens: list[IssuedToken],
    script: Browser,
    open_browser: OpenBrowser,
    make_credentials: MakeCredentials,
) -> None:
    boris = make_credentials("boris")
    boris_browser = open_browser()
    boris_browser.sign_in(boris.login, boris.password)
    boris_token = boris_browser.issue_token({"name": "boris"}).json()

    alices_owners = [
        alices_browser.client.get(ME).json()["id"],
        *(
            script.client.get(ME, headers=bearer(token["token"])).json()["id"]
            for token in alices_tokens
        ),
    ]
    boris_owner = script.client.get(ME, headers=bearer(boris_token["token"])).json()

    assert alices_owners == [str(alice.owner_id)] * 3
    assert boris_owner["id"] == str(boris.owner_id)


def test_a_cookie_mutation_without_a_csrf_token_gets_403(
    alices_browser: Browser,
) -> None:
    response = alices_browser.client.post(TOKENS, json={"name": "no csrf"})

    assert reason(response) == (403, "csrf_invalid")


def test_a_token_creation_request_sent_with_a_bearer_token_gets_403(
    alices_tokens: list[IssuedToken], script: Browser
) -> None:
    response = script.client.post(
        TOKENS, json={"name": "by token"}, headers=bearer(alices_tokens[0]["token"])
    )

    assert reason(response) == (403, "session_required")


def test_an_invalid_login_gets_401(
    open_browser: OpenBrowser, alice: Credentials
) -> None:
    response = open_browser().sign_in(alice.login, "not the password")

    assert reason(response) == (401, "invalid_credentials")


def test_the_ended_session_gets_401(alices_browser: Browser) -> None:
    cookie = alices_browser.client.cookies[SESSION_COOKIE]

    signed_out = alices_browser.sign_out()
    alices_browser.client.cookies.set(
        SESSION_COOKIE, cookie, domain=alices_browser.client.base_url.host
    )

    assert signed_out.status_code == 204
    assert reason(alices_browser.client.get(ME)) == (401, "invalid_session")


def test_a_token_revoked_from_a_new_session_gets_401_and_the_other_still_works(
    alices_browser: Browser,
    alice: Credentials,
    alices_tokens: list[IssuedToken],
    script: Browser,
    open_browser: OpenBrowser,
) -> None:
    revoked, kept = alices_tokens
    alices_browser.sign_out()
    new_session = open_browser()
    new_session.sign_in(alice.login, alice.password)

    revocation = new_session.revoke_token(revoked["id"])

    assert revocation.status_code == 204
    assert reason(script.client.get(ME, headers=bearer(revoked["token"]))) == (
        401,
        "invalid_token",
    )
    assert script.client.get(ME, headers=bearer(kept["token"])).status_code == 200


def test_an_expired_token_gets_401(
    alices_browser: Browser, script: Browser, clock: FixedClock
) -> None:
    expires_at = clock.now() + timedelta(days=1)
    token = alices_browser.issue_token(
        {"name": "short", "expires_at": expires_at.isoformat()}
    ).json()["token"]

    clock.advance(timedelta(days=1) - timedelta(seconds=1))
    just_before = script.client.get(ME, headers=bearer(token))
    clock.advance(timedelta(seconds=1))
    at_expiry = script.client.get(ME, headers=bearer(token))

    assert just_before.status_code == 200
    assert reason(at_expiry) == (401, "invalid_token")


def test_listing_tokens_never_returns_their_secrets(
    alices_browser: Browser, alices_tokens: list[IssuedToken]
) -> None:
    listing = alices_browser.client.get(TOKENS)

    assert listing.status_code == 200
    assert sorted(item["id"] for item in listing.json()) == sorted(
        token["id"] for token in alices_tokens
    )
    for token in alices_tokens:
        assert token["token"].removeprefix("plt_") not in listing.text


def test_an_invalid_bearer_token_gets_401_even_with_a_valid_cookie(
    alices_browser: Browser,
) -> None:
    response = alices_browser.client.get(ME, headers=bearer(f"plt_{'A' * 43}"))

    assert reason(response) == (401, "invalid_token")


def test_disabling_a_user_cuts_off_all_of_their_sessions_and_tokens(
    alices_browser: Browser,
    alice: Credentials,
    alices_tokens: list[IssuedToken],
    script: Browser,
    api_uow: UnitOfWork,
) -> None:
    disable_user(api_uow, alice.login)

    statuses = [
        alices_browser.client.get(ME).status_code,
        *(
            script.client.get(ME, headers=bearer(token["token"])).status_code
            for token in alices_tokens
        ),
    ]

    assert statuses == [401, 401, 401]

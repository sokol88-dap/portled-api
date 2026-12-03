"""Browser sign-in and sign-out: credentials, CSRF, rate limiting and the session
cookie (docs/security.md, docs/api.md#sign-in-tokens-and-pages).

Every test signs in from a browser at an address of its own, as a user of its
own, so the sign-in limits one test reaches never refuse another's sign-ins.
"""

import secrets
from datetime import timedelta
from typing import TYPE_CHECKING

import httpx2
import pytest
from argon2 import PasswordHasher
from sqlalchemy import select, update

from src.auth import repository
from src.auth.repository import NewSession
from src.auth.service import MAX_PASSWORD_LENGTH, create_user, disable_user
from src.auth.tables import users
from src.catalog.core.settings import OwnerSettings
from src.common.clock import FixedClock
from src.config import ApiSettings
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import Browser, Credentials, MakeCredentials, OpenBrowser

LOGIN = "/api/v1/auth/login"
LOGOUT = "/api/v1/auth/logout"
ME = "/api/v1/auth/me"
SESSION_COOKIE = "__Host-portled_session"
WRONG_PASSWORD = "not the password"


@pytest.fixture
def alice(make_credentials: MakeCredentials) -> Credentials:
    return make_credentials("alice")


def unknown_login() -> str:
    return f"nobody-{secrets.token_hex(4)}"


def reason(response: httpx2.Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["reason"]


def cookie_attributes(response: httpx2.Response, name: str) -> set[str]:
    """The attributes of the ``Set-Cookie`` header for ``name``, without its value."""
    [header] = [
        header
        for header in response.headers.get_list("set-cookie")
        if header.startswith(f"{name}=")
    ]
    _value, *attributes = header.split("; ")
    return set(attributes)


def carry(browser: Browser, secret: str) -> None:
    """Put a session cookie in the browser, as if the app had set it."""
    browser.client.cookies.set(
        SESSION_COOKIE, secret, domain=browser.client.base_url.host
    )


def fail_to_sign_in(browser: Browser, login: str, times: int) -> list[int]:
    return [browser.sign_in(login, WRONG_PASSWORD).status_code for _ in range(times)]


def fail_to_sign_in_as_strangers(browser: Browser, times: int) -> list[int]:
    """Fail with a different unknown login each time, so only the address counts."""
    return [
        browser.sign_in(unknown_login(), WRONG_PASSWORD).status_code
        for _ in range(times)
    ]


# Credentials


def test_the_right_password_signs_in_and_redirects_to_the_login_page(
    browser: Browser, alice: Credentials
) -> None:
    response = browser.sign_in(alice.login, alice.password)

    assert (response.status_code, response.headers["location"]) == (303, "/login")
    assert browser.client.get(ME).json() == {
        "id": str(alice.owner_id),
        "login": alice.login,
        "csrf_token": browser.form_token(),
    }


def test_the_login_is_matched_after_normalisation(
    browser: Browser, alice: Credentials
) -> None:
    response = browser.sign_in(f"  {alice.login.upper()} ", alice.password)

    assert response.status_code == 303


def test_an_unknown_login_and_a_wrong_password_get_the_same_401(
    browser: Browser, alice: Credentials
) -> None:
    unknown = browser.sign_in(unknown_login(), alice.password)
    wrong = browser.sign_in(alice.login, WRONG_PASSWORD)

    assert (unknown.status_code, unknown.json()) == (wrong.status_code, wrong.json())
    assert reason(wrong) == (401, "invalid_credentials")
    assert "set-cookie" not in wrong.headers


def test_a_disabled_user_gets_the_same_401(
    browser: Browser, alice: Credentials, api_uow: UnitOfWork
) -> None:
    disable_user(api_uow, alice.login)

    response = browser.sign_in(alice.login, alice.password)

    assert reason(response) == (401, "invalid_credentials")


def test_an_outdated_hash_is_replaced_at_sign_in(
    browser: Browser, alice: Credentials, api_uow: UnitOfWork
) -> None:
    weak_hash = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash(
        alice.password
    )
    with api_uow.owner_transaction(alice.owner_id) as session:
        session.execute(update(users).values(password_hash=weak_hash))

    browser.sign_in(alice.login, alice.password)

    with api_uow.owner_transaction(alice.owner_id) as session:
        stored = session.scalar(select(users.c.password_hash))
    assert stored is not None and stored != weak_hash
    assert not PasswordHasher().check_needs_rehash(stored)
    assert PasswordHasher().verify(stored, alice.password)


# Rate limiting (docs/security.md#rate-limiting)


def test_the_sixth_failure_within_15_minutes_gets_429(
    browser: Browser, alice: Credentials
) -> None:
    failures = fail_to_sign_in(browser, alice.login, 5)

    response = browser.sign_in(alice.login, WRONG_PASSWORD)

    assert failures == [401] * 5
    assert reason(response) == (429, "rate_limited")
    assert response.headers["retry-after"] == "900"


def test_an_unknown_login_is_limited_too(browser: Browser) -> None:
    login = unknown_login()
    failures = fail_to_sign_in(browser, login, 5)

    response = browser.sign_in(login, WRONG_PASSWORD)

    assert failures == [401] * 5
    assert reason(response) == (429, "rate_limited")


def test_a_limited_login_is_refused_even_with_the_right_password(
    browser: Browser, alice: Credentials
) -> None:
    fail_to_sign_in(browser, alice.login, 5)

    response = browser.sign_in(alice.login, alice.password)

    assert reason(response) == (429, "rate_limited")
    assert browser.client.get(ME).status_code == 401


def test_the_limit_is_per_login_from_every_address(
    open_browser: OpenBrowser, alice: Credentials
) -> None:
    fail_to_sign_in(open_browser(), alice.login, 5)

    response = open_browser().sign_in(alice.login, alice.password)

    assert reason(response) == (429, "rate_limited")


def test_retry_after_counts_down_to_the_end_of_the_window(
    browser: Browser, alice: Credentials, clock: FixedClock
) -> None:
    fail_to_sign_in(browser, alice.login, 5)
    clock.advance(timedelta(minutes=10, seconds=30))

    response = browser.sign_in(alice.login, alice.password)

    assert response.headers["retry-after"] == "270"


def test_a_login_may_try_again_when_its_window_ends(
    browser: Browser, alice: Credentials, clock: FixedClock
) -> None:
    fail_to_sign_in(browser, alice.login, 5)
    clock.advance(timedelta(minutes=15))

    response = browser.sign_in(alice.login, alice.password)

    assert response.status_code == 303


def test_a_new_window_counts_from_zero(
    browser: Browser, alice: Credentials, clock: FixedClock
) -> None:
    fail_to_sign_in(browser, alice.login, 4)
    clock.advance(timedelta(minutes=15))

    failures = fail_to_sign_in(browser, alice.login, 5)

    assert failures == [401] * 5


def test_a_successful_sign_in_resets_the_logins_counter(
    open_browser: OpenBrowser, alice: Credentials
) -> None:
    browser = open_browser()
    fail_to_sign_in(browser, alice.login, 4)
    browser.sign_in(alice.login, alice.password)

    failures = fail_to_sign_in(open_browser(), alice.login, 5)

    assert failures == [401] * 5


def test_the_31st_failure_from_one_address_gets_429(
    open_browser: OpenBrowser, alice: Credentials
) -> None:
    browser = open_browser()
    failures = fail_to_sign_in_as_strangers(browser, 30)

    refused = browser.sign_in(alice.login, alice.password)
    elsewhere = open_browser().sign_in(alice.login, alice.password)

    assert failures == [401] * 30
    assert reason(refused) == (429, "rate_limited")
    assert elsewhere.status_code == 303


def test_attempts_from_a_blocked_address_never_count_against_a_login(
    open_browser: OpenBrowser, alice: Credentials
) -> None:
    blocked = open_browser()
    fail_to_sign_in_as_strangers(blocked, 30)

    refused = fail_to_sign_in(blocked, alice.login, 6)
    elsewhere = open_browser().sign_in(alice.login, alice.password)

    assert refused == [429] * 6
    assert elsewhere.status_code == 303


def test_a_successful_sign_in_is_not_counted_against_its_address(
    browser: Browser, alice: Credentials
) -> None:
    fail_to_sign_in_as_strangers(browser, 29)
    browser.sign_in(alice.login, alice.password)
    browser.client.cookies.clear()  # signed out, so GET /login shows the form again

    statuses = fail_to_sign_in_as_strangers(browser, 2)

    assert statuses == [401, 429]


# Request bodies (docs/security.md#rate-limiting)


def test_the_longest_password_users_create_accepts_can_sign_in(
    browser: Browser, api_uow: UnitOfWork
) -> None:
    # Four UTF-8 bytes each, so twelve once percent-encoded in the form.
    login, password = unknown_login(), "\U0001f511" * MAX_PASSWORD_LENGTH
    create_user(api_uow, login, password, OwnerSettings())

    response = browser.sign_in(login, password)

    assert response.status_code == 303


def test_a_sign_in_sent_with_a_trailing_slash_is_never_redirected(
    browser: Browser, alice: Credentials
) -> None:
    # Sent as a proxy that ends TLS forwards it, over plain HTTP. A redirect
    # would name http://, and a client that follows a 307 sends the password
    # again, unencrypted.
    response = browser.client.post(
        f"http://ledger.example{LOGIN}/",
        data={"login": alice.login, "password": alice.password},
    )

    assert response.status_code == 404
    assert "location" not in response.headers


def test_a_sign_in_body_over_16_kib_gets_413(
    browser: Browser, alice: Credentials
) -> None:
    form = {
        "login": alice.login,
        "password": "x" * 17000,
        "_csrf": browser.form_token(),
    }

    response = browser.client.post(LOGIN, data=form)

    assert reason(response) == (413, "content_too_large")


def test_a_streamed_body_over_16_kib_gets_413(browser: Browser) -> None:
    # Sent in chunks, without Content-Length, so only the bytes read count.
    chunks = (b"password=" + b"x" * 4096 for _ in range(5))

    response = browser.client.post(
        LOGIN,
        content=chunks,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    assert "content-length" not in response.request.headers
    assert reason(response) == (413, "content_too_large")


def test_a_file_sent_to_sign_in_gets_413(browser: Browser) -> None:
    response = browser.client.post(
        LOGIN, files={"upload": ("statement.csv", b"x" * 100_000)}
    )

    assert reason(response) == (413, "content_too_large")


# CSRF on the sign-in form (docs/security.md#csrf)


def test_a_form_left_open_in_another_tab_still_signs_in(
    browser: Browser, alice: Credentials
) -> None:
    first_tab = browser.form_token()
    browser.form_token()  # the sign-in page, opened again in a second tab

    response = browser.client.post(
        LOGIN,
        data={"login": alice.login, "password": alice.password, "_csrf": first_tab},
    )

    assert response.status_code == 303


@pytest.mark.parametrize(
    "form_token", [None, "", "not-the-token"], ids=["missing", "empty", "wrong"]
)
def test_a_sign_in_without_the_forms_token_gets_403(
    browser: Browser, alice: Credentials, form_token: str | None
) -> None:
    browser.form_token()  # sets the pre-session cookie
    form = {"login": alice.login, "password": alice.password}
    if form_token is not None:
        form["_csrf"] = form_token

    response = browser.client.post(LOGIN, data=form)

    assert reason(response) == (403, "csrf_invalid")
    assert browser.client.get(ME).status_code == 401


def test_a_token_without_its_pre_session_cookie_gets_403(
    browser: Browser, alice: Credentials
) -> None:
    token = browser.form_token()
    browser.client.cookies.clear()

    response = browser.client.post(
        LOGIN, data={"login": alice.login, "password": alice.password, "_csrf": token}
    )

    assert reason(response) == (403, "csrf_invalid")


def test_a_token_from_another_browsers_page_gets_403(
    open_browser: OpenBrowser, alice: Credentials
) -> None:
    browser = open_browser()
    browser.form_token()
    token = open_browser().form_token()

    response = browser.client.post(
        LOGIN, data={"login": alice.login, "password": alice.password, "_csrf": token}
    )

    assert reason(response) == (403, "csrf_invalid")


def test_a_csrf_failure_is_checked_before_the_form_fields(browser: Browser) -> None:
    response = browser.client.post(LOGIN, data={})

    assert reason(response) == (403, "csrf_invalid")


def test_a_csrf_failure_is_not_a_failed_sign_in(
    browser: Browser, alice: Credentials
) -> None:
    browser.form_token()
    refused = [
        browser.client.post(
            LOGIN, data={"login": alice.login, "password": WRONG_PASSWORD}
        ).status_code
        for _ in range(6)
    ]

    response = browser.sign_in(alice.login, alice.password)

    assert refused == [403] * 6
    assert response.status_code == 303


# Sign-out and the session cookie (docs/security.md#sessions-and-cookies)


def test_after_logout_the_old_cookie_gets_401(
    browser: Browser, alice: Credentials
) -> None:
    browser.sign_in(alice.login, alice.password)
    cookie = browser.client.cookies[SESSION_COOKIE]

    response = browser.sign_out()
    carry(browser, cookie)
    replayed = browser.client.get(ME)

    assert response.status_code == 204
    assert "Max-Age=0" in cookie_attributes(response, SESSION_COOKIE)
    assert reason(replayed) == (401, "invalid_session")


def test_logout_accepts_the_token_in_the_x_csrf_token_header(
    browser: Browser, alice: Credentials
) -> None:
    browser.sign_in(alice.login, alice.password)
    token = browser.form_token()

    response = browser.client.post(LOGOUT, headers={"X-CSRF-Token": token})

    assert response.status_code == 204
    assert browser.client.get(ME).status_code == 401


@pytest.mark.parametrize(
    "form", [{}, {"_csrf": "not-the-token"}], ids=["missing", "wrong"]
)
def test_logout_without_the_sessions_token_gets_403_and_keeps_the_session(
    browser: Browser, alice: Credentials, form: dict[str, str]
) -> None:
    browser.sign_in(alice.login, alice.password)

    response = browser.client.post(LOGOUT, data=form)

    assert reason(response) == (403, "csrf_invalid")
    assert browser.client.get(ME).status_code == 200


def test_another_sessions_token_cannot_sign_out(
    open_browser: OpenBrowser, alice: Credentials
) -> None:
    browser, other = open_browser(), open_browser()
    browser.sign_in(alice.login, alice.password)
    other.sign_in(alice.login, alice.password)

    response = browser.client.post(LOGOUT, data={"_csrf": other.form_token()})

    assert reason(response) == (403, "csrf_invalid")


def test_logout_without_a_session_gets_401(browser: Browser) -> None:
    response = browser.client.post(LOGOUT, data={"_csrf": browser.form_token()})

    assert reason(response) == (401, "not_authenticated")


def test_a_sign_in_that_fails_keeps_the_session_the_browser_carried(
    open_browser: OpenBrowser,
    alice: Credentials,
    make_credentials: MakeCredentials,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alices_browser = open_browser()
    alices_browser.sign_in(alice.login, alice.password)
    carried = alices_browser.client.cookies[SESSION_COOKIE]
    boris = make_credentials("boris")
    browser = open_browser()
    token = browser.form_token()
    carry(browser, carried)

    def database_gone(_session: object, _new: NewSession) -> None:
        raise RuntimeError("the database went away")

    monkeypatch.setattr(repository, "insert_session", database_gone)
    response = browser.client.post(
        LOGIN, data={"login": boris.login, "password": boris.password, "_csrf": token}
    )

    assert response.status_code == 500
    assert alices_browser.client.get(ME).status_code == 200


def test_signing_in_ends_the_session_the_browser_carried(
    open_browser: OpenBrowser, alice: Credentials, make_credentials: MakeCredentials
) -> None:
    alices_browser = open_browser()
    alices_browser.sign_in(alice.login, alice.password)
    carried = alices_browser.client.cookies[SESSION_COOKIE]
    boris = make_credentials("boris")
    browser = open_browser()
    token = browser.form_token()
    carry(browser, carried)

    response = browser.client.post(
        LOGIN, data={"login": boris.login, "password": boris.password, "_csrf": token}
    )

    assert response.status_code == 303
    assert browser.client.cookies[SESSION_COOKIE] != carried
    assert reason(alices_browser.client.get(ME)) == (401, "invalid_session")


def test_over_https_the_session_cookie_is_host_only_secure_and_lax(
    browser: Browser, alice: Credentials
) -> None:
    response = browser.sign_in(alice.login, alice.password)

    assert cookie_attributes(response, SESSION_COOKIE) == {
        "HttpOnly",
        "Max-Age=28800",
        "Path=/",
        "SameSite=lax",
        "Secure",
    }


def test_in_local_http_mode_the_session_cookie_drops_secure_and_the_prefix(
    open_browser: OpenBrowser, local_api_settings: ApiSettings, alice: Credentials
) -> None:
    browser = open_browser(local_api_settings)

    response = browser.sign_in(alice.login, alice.password)

    assert response.status_code == 303
    assert cookie_attributes(response, "portled_session") == {
        "HttpOnly",
        "Max-Age=28800",
        "Path=/",
        "SameSite=lax",
    }
    assert browser.client.get(ME).status_code == 200

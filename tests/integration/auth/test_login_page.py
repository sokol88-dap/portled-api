"""``GET /login``: the sign-in form, or the signed-in view
(docs/api.md#sign-in-tokens-and-pages, docs/security.md#csrf)."""

from typing import TYPE_CHECKING

import httpx2

if TYPE_CHECKING:
    from conftest import Browser, MakeCredentials, OpenBrowser

PRESESSION_COOKIE = "__Host-portled_presession"


def cookie_attributes(response: httpx2.Response, name: str) -> set[str]:
    [header] = [
        header
        for header in response.headers.get_list("set-cookie")
        if header.startswith(f"{name}=")
    ]
    _value, *attributes = header.split("; ")
    return set(attributes)


def test_the_signed_out_page_is_the_sign_in_form(browser: Browser) -> None:
    page = browser.client.get("/login")

    assert page.status_code == 200
    assert page.headers["content-type"] == "text/html; charset=utf-8"
    assert 'action="/api/v1/auth/login"' in page.text
    assert 'name="login"' in page.text
    assert 'name="password"' in page.text


def test_the_sign_in_form_sets_a_strict_pre_session_cookie(browser: Browser) -> None:
    page = browser.client.get("/login")

    assert cookie_attributes(page, PRESESSION_COOKIE) == {
        "HttpOnly",
        "Max-Age=3600",
        "Path=/",
        "SameSite=strict",
        "Secure",
    }


def test_a_second_visit_keeps_the_pre_session(browser: Browser) -> None:
    # A form already open in another tab stays valid.
    first = browser.form_token()
    second = browser.form_token()

    assert first == second


def test_browsers_get_pre_sessions_of_their_own(open_browser: OpenBrowser) -> None:
    assert open_browser().form_token() != open_browser().form_token()


def test_the_signed_in_page_shows_the_login_and_a_sign_out_button(
    browser: Browser, make_credentials: MakeCredentials
) -> None:
    alice = make_credentials("alice")
    browser.sign_in(alice.login, alice.password)

    page = browser.client.get("/login")

    assert page.status_code == 200
    assert alice.login in page.text
    assert 'action="/api/v1/auth/logout"' in page.text
    assert '<script src="/static/login.js"></script>' in page.text
    # Where the script tells the user that signing out failed.
    assert '<p id="sign-out-failed" role="alert" hidden></p>' in page.text
    assert PRESESSION_COOKIE not in page.headers.get("set-cookie", "")


def test_the_signed_in_page_has_the_token_list_and_the_issue_form(
    browser: Browser, make_credentials: MakeCredentials
) -> None:
    alice = make_credentials("alice")
    browser.sign_in(alice.login, alice.password)

    page = browser.client.get("/login")

    # The script reads the session's CSRF token from the meta tag for its token
    # requests (docs/security.md#csrf).
    assert f'<meta name="csrf-token" content="{browser.form_token()}">' in page.text
    assert '<form id="issue-token">' in page.text
    assert '<tbody id="tokens">' in page.text
    assert '<p id="tokens-failed" role="alert" hidden></p>' in page.text


def test_the_sign_in_form_has_no_token_controls(browser: Browser) -> None:
    page = browser.client.get("/login")

    assert "csrf-token" not in page.text
    assert "issue-token" not in page.text


def test_the_page_is_never_cached(browser: Browser) -> None:
    page = browser.client.get("/login")

    assert page.headers["cache-control"] == "no-store"


def test_the_sign_out_script_is_served(browser: Browser) -> None:
    script = browser.client.get("/static/login.js")

    assert script.status_code == 200
    assert script.headers["content-type"] == "text/javascript; charset=utf-8"
    assert "sign-out" in script.text


def test_the_script_manages_tokens(browser: Browser) -> None:
    script = browser.client.get("/static/login.js")

    assert "/api/v1/auth/tokens" in script.text
    assert "X-CSRF-Token" in script.text

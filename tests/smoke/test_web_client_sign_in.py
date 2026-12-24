"""Signing in and out as the web interface portled-ui does, at the real Keycloak.

Nothing listens at the web interface's address: a test reads where Keycloak sends the
browser, and never follows it. A call that takes a token, a code or the secret runs
before the ``assert``, as in ``test_oidc_end_to_end.py``.
"""

import html
import re
import time
from collections.abc import Iterator
from dataclasses import replace
from typing import Any, cast
from urllib.parse import parse_qs, urljoin

import httpx2
import pytest

from support.keycloak import (
    LOGIN_FORM,
    SWAGGER_CLIENT,
    KeycloakAdmin,
    Person,
    SignInClient,
    Stack,
    Tokens,
    ask_for_code,
    code_in,
    exchange,
    login_page,
    me,
    new_browser,
    required,
    sign_in,
    sign_in_with,
    stack_under_test,
    swagger_client,
    tokens_for,
    unverified_claims,
)

pytestmark = pytest.mark.smoke

WEB_CLIENT = "portled-ui"
# The default of PORTLED_UI_PUBLIC_URL.
UI_URL = "http://127.0.0.1:3000"
CALLBACK = f"{UI_URL}/auth/callback"
SIGNED_OUT = f"{UI_URL}/signed-out"
# Long enough to sign in, and short enough to wait for.
SHORT_SESSION_SECONDS = 5
SIGN_OUT_FORM = re.compile(
    r'<form[^>]*action="([^"]*/logout/logout-confirm[^"]*)".*?'
    r'name="session_code" value="([^"]+)"',
    re.DOTALL,
)


@pytest.fixture(scope="module")
def stack() -> Stack:
    return stack_under_test()


@pytest.fixture(scope="module")
def admin(stack: Stack) -> Iterator[KeycloakAdmin]:
    admin = KeycloakAdmin(stack, required("PORTLED_SMOKE_KEYCLOAK_ADMIN_PASSWORD"))
    yield admin
    admin.clean_up()


@pytest.fixture(scope="module")
def alice(admin: KeycloakAdmin) -> Person:
    return admin.add_person("alice")


@pytest.fixture(scope="module")
def web(admin: KeycloakAdmin) -> SignInClient:
    return SignInClient(
        client_id=WEB_CLIENT,
        redirect_uri=CALLBACK,
        scope="openid profile",
        response_mode="query",
        secret=admin.client_secret(WEB_CLIENT),
    )


@pytest.fixture
def browser() -> Iterator[httpx2.Client]:
    with new_browser() as browser:
        yield browser


def refresh(stack: Stack, web: SignInClient, tokens: Tokens) -> httpx2.Response:
    return httpx2.post(
        f"{stack.issuer}/protocol/openid-connect/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tokens.refresh_token,
            **web.credentials,
        },
    )


def refusal(response: httpx2.Response) -> tuple[int, str | None]:
    return response.status_code, response.json().get("error")


def revoke(stack: Stack, web: SignInClient, tokens: Tokens) -> int:
    """What portled-ui's server does first when a person signs out."""
    return httpx2.post(
        f"{stack.issuer}/protocol/openid-connect/revoke",
        data={
            "token": tokens.refresh_token,
            "token_type_hint": "refresh_token",
            **web.credentials,
        },
    ).status_code


def open_end_session(
    stack: Stack, browser: httpx2.Client, back_to: str = SIGNED_OUT
) -> httpx2.Response:
    """Where portled-ui then sends the browser, without an ``id_token_hint``."""
    return browser.get(
        f"{stack.issuer}/protocol/openid-connect/logout",
        params={"client_id": WEB_CLIENT, "post_logout_redirect_uri": back_to},
    )


def asks_for_a_password(
    stack: Stack, browser: httpx2.Client, web: SignInClient
) -> bool:
    """Whether a new sign-in in this browser shows the password form."""
    page = ask_for_code(stack, browser, web).answer
    return (
        page.status_code == 200
        and LOGIN_FORM.search(page.text) is not None
        and 'name="password"' in page.text
    )


def redirect_of(response: httpx2.Response) -> tuple[int, str | None]:
    return response.status_code, response.headers.get("location")


def test_a_person_signs_in_with_pkce_and_the_secret_and_is_the_same_user(
    stack: Stack, alice: Person, web: SignInClient
) -> None:
    tokens = sign_in(stack, alice, web)
    name = unverified_claims(tokens.id_token)["name"]
    through_web = me(stack, tokens.access_token)
    through_docs = me(stack, sign_in(stack, alice).access_token)

    assert name == "Alice Example"
    assert through_web.status_code == 200, through_web.text
    assert through_web.json()["subject"] == alice.user_id
    assert through_web.json()["id"] == through_docs.json()["id"]


def test_a_refresh_token_is_rotated_and_works_only_once(
    stack: Stack, alice: Person, web: SignInClient
) -> None:
    tokens = sign_in(stack, alice, web)

    renewed = refresh(stack, web, tokens)
    replayed = refresh(stack, web, tokens)

    renewed_status = renewed.status_code
    assert renewed_status == 200
    rotated = renewed.json()["refresh_token"] != tokens.refresh_token
    assert rotated
    assert refusal(replayed) == (400, "invalid_grant")


def test_signing_out_ends_keycloaks_session_without_a_question(
    stack: Stack, browser: httpx2.Client, alice: Person, web: SignInClient
) -> None:
    tokens = sign_in_with(browser, stack, alice, web)

    revoked = revoke(stack, web, tokens)
    ended = open_end_session(stack, browser)

    refreshed = refusal(refresh(stack, web, tokens))
    password_asked = asks_for_a_password(stack, browser, web)
    assert revoked == 200
    assert redirect_of(ended) == (302, SIGNED_OUT)
    assert refreshed == (400, "invalid_grant")
    assert password_asked


def sign_in_through_both(
    stack: Stack, browser: httpx2.Client, person: Person, web: SignInClient
) -> Tokens:
    """Sign in through portled-ui, then through the documentation without a password.
    Return the tokens of portled-ui."""
    tokens = sign_in_with(browser, stack, person, web)
    request = ask_for_code(stack, browser, swagger_client(stack))
    others = tokens_for(stack, request, request.answer)
    session = unverified_claims(tokens.id_token)["sid"]
    shared = unverified_claims(others.id_token)["sid"] == session
    assert shared, "the two clients don't share Keycloak's session"
    return tokens


def test_confirming_keycloaks_question_ends_a_session_another_client_shares(
    stack: Stack, browser: httpx2.Client, alice: Person, web: SignInClient
) -> None:
    tokens = sign_in_through_both(stack, browser, alice, web)

    revoked = revoke(stack, web, tokens)
    question = open_end_session(stack, browser)
    form = SIGN_OUT_FORM.search(question.text)
    assert (revoked, question.status_code) == (200, 200)
    assert form is not None, "Keycloak didn't ask"
    confirmed = browser.post(
        urljoin(str(question.url), html.unescape(form[1])),
        data={"session_code": html.unescape(form[2]), "confirmLogout": "yes"},
    )

    refreshed = refusal(refresh(stack, web, tokens))
    password_asked = asks_for_a_password(stack, browser, web)
    assert redirect_of(confirmed) == (302, SIGNED_OUT)
    assert refreshed == (400, "invalid_grant")
    assert password_asked


def test_a_session_another_client_shares_stays_while_the_question_is_unanswered(
    stack: Stack, browser: httpx2.Client, alice: Person, web: SignInClient
) -> None:
    tokens = sign_in_through_both(stack, browser, alice, web)

    revoked = revoke(stack, web, tokens)
    question = open_end_session(stack, browser)

    asked = SIGN_OUT_FORM.search(question.text) is not None
    refreshed = refusal(refresh(stack, web, tokens))
    request = ask_for_code(stack, browser, web)
    code_without_a_password = bool(code_in(request, request.answer))
    assert (revoked, question.status_code) == (200, 200)
    assert asked
    assert refreshed == (400, "invalid_grant")
    assert code_without_a_password


def test_a_refresh_token_can_be_revoked_again(
    stack: Stack, alice: Person, web: SignInClient
) -> None:
    tokens = sign_in(stack, alice, web)

    first = revoke(stack, web, tokens)
    second = revoke(stack, web, tokens)

    assert (first, second) == (200, 200)


def test_an_expired_refresh_token_can_be_revoked(
    stack: Stack, admin: KeycloakAdmin, alice: Person, web: SignInClient
) -> None:
    with admin.short_sessions(WEB_CLIENT, SHORT_SESSION_SECONDS):
        tokens = sign_in(stack, alice, web)
        expires_at = unverified_claims(tokens.refresh_token)["exp"]
        assert isinstance(expires_at, int)
        remaining = expires_at - time.time()
        assert remaining <= SHORT_SESSION_SECONDS + 1
        # Keycloak counts whole seconds.
        time.sleep(max(remaining, 0) + 1)

        refreshed = refusal(refresh(stack, web, tokens))
        revoked = revoke(stack, web, tokens)

    assert refreshed == (400, "invalid_grant")
    assert revoked == 200


def test_another_redirect_address_is_refused_without_a_redirect(
    stack: Stack, browser: httpx2.Client, web: SignInClient
) -> None:
    elsewhere = replace(web, redirect_uri=f"{UI_URL}/elsewhere")

    answer = ask_for_code(stack, browser, elsewhere).answer

    assert redirect_of(answer) == (400, None)


def test_another_address_after_signing_out_is_refused_without_a_redirect(
    stack: Stack, browser: httpx2.Client, alice: Person, web: SignInClient
) -> None:
    tokens = sign_in_with(browser, stack, alice, web)
    revoked = revoke(stack, web, tokens)

    answer = open_end_session(stack, browser, back_to=f"{UI_URL}/elsewhere")

    assert revoked == 200
    assert redirect_of(answer) == (400, None)


def test_a_sign_in_without_pkce_is_sent_back_with_an_error_and_no_code(
    stack: Stack, browser: httpx2.Client
) -> None:
    answer = browser.get(
        f"{stack.issuer}/protocol/openid-connect/auth",
        params={
            "client_id": WEB_CLIENT,
            "redirect_uri": CALLBACK,
            "response_type": "code",
            "scope": "openid profile",
        },
    )

    status, location = redirect_of(answer)
    address, _, query = (location or "").partition("?")
    given = parse_qs(query)
    has_code = "code" in given
    assert (status, address) == (302, CALLBACK)
    assert given["error"] == ["invalid_request"]
    assert not has_code


def test_a_code_exchanged_without_the_secret_gets_401(
    stack: Stack, browser: httpx2.Client, alice: Person, web: SignInClient
) -> None:
    page = login_page(stack, browser, web)
    answer = page.submit(browser, alice.username, alice.password)
    without_secret = replace(page.request, client=replace(web, secret=None))

    refused = exchange(stack, without_secret, answer)

    has_token = "access_token" in refused.json()
    assert refused.status_code == 401
    assert not has_token


def test_client_credentials_get_no_token(stack: Stack, web: SignInClient) -> None:
    refused = httpx2.post(
        f"{stack.issuer}/protocol/openid-connect/token",
        data={"grant_type": "client_credentials", **web.credentials},
    )

    has_token = "access_token" in refused.json()
    assert refusal(refused) == (401, "unauthorized_client")
    assert not has_token


# The realm's settings of the client, but its attributes, mappers and scopes.
SETTINGS = {
    "enabled": True,
    "publicClient": False,
    "clientAuthenticatorType": "client-secret",
    "standardFlowEnabled": True,
    "implicitFlowEnabled": False,
    "directAccessGrantsEnabled": False,
    "serviceAccountsEnabled": False,
    "frontchannelLogout": False,
    "redirectUris": [CALLBACK],
    "webOrigins": [],
}
ATTRIBUTES = {
    "pkce.code.challenge.method": "S256",
    "access.token.header.type.rfc9068": "true",
    "oauth2.device.authorization.grant.enabled": "false",
    "post.logout.redirect.uris": SIGNED_OUT,
}


def test_the_realm_gives_the_web_interface_exactly_its_settings(
    admin: KeycloakAdmin, web: SignInClient
) -> None:
    """The import holds no secret: Keycloak generated the one it has."""
    client = json_client(admin, WEB_CLIENT)
    documentation = json_client(admin, SWAGGER_CLIENT)

    settings = {name: client[name] for name in SETTINGS}
    attributes = {name: client["attributes"].get(name) for name in ATTRIBUTES}
    # Keycloak's own, because the file lists no client scopes.
    has_keycloaks_scopes = "profile" in client["defaultClientScopes"]
    # A boolean, so a failure never prints the secret.
    long_enough = len(web.secret or "") >= 32
    assert settings == SETTINGS
    assert attributes == ATTRIBUTES
    assert mappers_of(client) == mappers_of(documentation)
    assert has_keycloaks_scopes
    assert long_enough


def json_client(admin: KeycloakAdmin, client_id: str) -> dict[str, Any]:
    # Any, because this test reads fields of many shapes from Keycloak's JSON.
    return cast("dict[str, Any]", admin.client(client_id))


def mappers_of(client: dict[str, Any]) -> dict[str, tuple[str, dict[str, str]]]:
    """Each protocol mapper's kind and settings, by its name, without its ID."""
    return {
        each["name"]: (each["protocolMapper"], each["config"])
        for each in client["protocolMappers"]
    }

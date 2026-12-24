"""The running Compose stack of the smoke tests, and people who sign in at its real
Keycloak.

A failing ``assert`` prints every call inside it, and CI keeps the log. So a test makes
a call that takes a token or a code before the ``assert``.
"""

import base64
import hashlib
import html
import json
import os
import re
import secrets
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.cookiejar import CookieJar, DefaultCookiePolicy
from http.cookies import SimpleCookie
from typing import cast
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

ME = "/api/v1/auth/me"
REALM = "portled"
SWAGGER_CLIENT = "portled-swagger"
USER_ROLE = "portled-user"
# In seconds. The first answer of a service that has just started can take longer than
# the 5 seconds httpx2 waits by default.
FIRST_ANSWER_TIMEOUT = 30
CLIENT_SESSION_LIMITS = ("client.session.idle.timeout", "client.session.max.lifespan")
LOGIN_FORM = re.compile(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"')


def required(variable: str) -> str:
    value = os.environ.get(variable)
    if not value:
        pytest.fail(f"{variable} must be set to test against a running stack")
    return value


@dataclass(frozen=True)
class Stack:
    api_url: str
    keycloak_url: str
    # The Docker network the extractor shares with the API, Keycloak and the store.
    link_network: str

    @property
    def issuer(self) -> str:
        return f"{self.keycloak_url}/realms/{REALM}"

    @property
    def redirect_uri(self) -> str:
        return f"{self.api_url}/docs/oauth2-redirect"


def stack_under_test() -> Stack:
    return Stack(
        api_url=required("PORTLED_SMOKE_BASE_URL").rstrip("/"),
        keycloak_url=required("PORTLED_SMOKE_KEYCLOAK_URL").rstrip("/"),
        link_network=os.environ.get("PORTLED_SMOKE_LINK_NETWORK") or "portled-link",
    )


@dataclass(frozen=True)
class Person:
    user_id: str
    username: str
    password: str = field(repr=False)


@dataclass(frozen=True)
class SignInClient:
    """A client that acts for a person, and how it asks Keycloak for a code."""

    client_id: str
    redirect_uri: str
    scope: str
    response_mode: str
    # A public client has none.
    secret: str | None = field(default=None, repr=False)

    @property
    def credentials(self) -> dict[str, str]:
        """What it sends to an endpoint that only clients call."""
        if self.secret is None:
            return {"client_id": self.client_id}
        return {"client_id": self.client_id, "client_secret": self.secret}


def swagger_client(stack: Stack) -> SignInClient:
    """As ``/docs`` signs in."""
    return SignInClient(SWAGGER_CLIENT, stack.redirect_uri, "openid", "fragment")


@dataclass(frozen=True)
class Tokens:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    id_token: str = field(repr=False)


class KeycloakAdmin:
    """Test set-up only: the application never calls the admin API."""

    def __init__(self, stack: Stack, password: str) -> None:
        self._stack = stack
        self._password = password
        self._http = self._sign_in()
        self._made: list[str] = []

    def _sign_in(self) -> httpx2.Client:
        keycloak_url = self._stack.keycloak_url
        token = httpx2.post(
            f"{keycloak_url}/realms/master/protocol/openid-connect/token",
            data={
                "grant_type": "password",
                "client_id": "admin-cli",
                "username": "admin",
                "password": self._password,
            },
        )
        token.raise_for_status()
        return httpx2.Client(
            base_url=f"{keycloak_url}/admin/realms/{REALM}",
            headers={"Authorization": f"Bearer {token.json()['access_token']}"},
        )

    def add_person(self, name: str, roles: tuple[str, ...] = (USER_ROLE,)) -> Person:
        username = f"{name}-{secrets.token_hex(4)}"
        password = secrets.token_urlsafe(18)
        response = self._http.post(
            "/users",
            json={
                "username": username,
                "email": f"{username}@example.test",
                "emailVerified": True,
                "firstName": name.title(),
                "lastName": "Example",
                "enabled": True,
                "credentials": [
                    {"type": "password", "value": password, "temporary": False}
                ],
            },
        )
        assert response.status_code == 201, response.text
        user_id = response.headers["location"].rsplit("/", 1)[1]
        self._made.append(f"/users/{user_id}")
        if roles:
            role_list = [self._http.get(f"/roles/{role}").json() for role in roles]
            self._http.post(
                f"/users/{user_id}/role-mappings/realm", json=role_list
            ).raise_for_status()
        return Person(user_id, username, password)

    def disable(self, person: Person) -> None:
        self._http.put(
            f"/users/{person.user_id}", json={"enabled": False}
        ).raise_for_status()

    def add_service(self, roles: tuple[str, ...] = ()) -> tuple[str, str]:
        """A service-account client with ``roles``. Return its ID and secret."""
        client_id = f"service-{secrets.token_hex(4)}"
        response = self._http.post(
            "/clients",
            json={
                "clientId": client_id,
                "publicClient": False,
                "serviceAccountsEnabled": True,
                "standardFlowEnabled": False,
                "directAccessGrantsEnabled": False,
                "attributes": {"access.token.header.type.rfc9068": "true"},
                "protocolMappers": [
                    {
                        "name": "portled-api audience",
                        "protocol": "openid-connect",
                        "protocolMapper": "oidc-audience-mapper",
                        "config": {
                            "included.custom.audience": "portled-api",
                            "access.token.claim": "true",
                        },
                    },
                    {
                        "name": "realm roles",
                        "protocol": "openid-connect",
                        "protocolMapper": "oidc-usermodel-realm-role-mapper",
                        "config": {
                            "claim.name": "roles",
                            "multivalued": "true",
                            "jsonType.label": "String",
                            "access.token.claim": "true",
                        },
                    },
                ],
            },
        )
        assert response.status_code == 201, response.text
        internal_id = response.headers["location"].rsplit("/", 1)[1]
        self._made.append(f"/clients/{internal_id}")
        if roles:
            account = self._http.get(
                f"/clients/{internal_id}/service-account-user"
            ).json()
            role_list = [self._http.get(f"/roles/{role}").json() for role in roles]
            self._http.post(
                f"/users/{account['id']}/role-mappings/realm", json=role_list
            ).raise_for_status()
        secret = self._http.get(f"/clients/{internal_id}/client-secret").json()
        return client_id, secret["value"]

    def client(self, client_id: str) -> dict[str, object]:
        [found] = self._http.get("/clients", params={"clientId": client_id}).json()
        client: dict[str, object] = found
        return client

    def client_secret(self, client_id: str) -> str:
        internal_id = self.client(client_id)["id"]
        secret = self._http.get(f"/clients/{internal_id}/client-secret").json()
        value: str = secret["value"]
        return value

    def service_account_roles(self, client_id: str) -> list[str]:
        internal_id = self.client(client_id)["id"]
        account = self._http.get(f"/clients/{internal_id}/service-account-user").json()
        mappings = self._http.get(f"/users/{account['id']}/role-mappings/realm").json()
        return sorted(role["name"] for role in mappings)

    @contextmanager
    def short_sessions(self, client_id: str, seconds: int) -> Generator[None]:
        """The client's sessions, and so its refresh tokens, last ``seconds``."""
        self._set_session_limits(client_id, str(seconds))
        try:
            yield
        finally:
            self._sign_in_again()
            # Keycloak removes an attribute that is given empty.
            self._set_session_limits(client_id, "")

    def _set_session_limits(self, client_id: str, seconds: str) -> None:
        """Send the whole client back: Keycloak fills in web origins from the redirect
        addresses when an update leaves them out."""
        client = self.client(client_id)
        # Keycloak's JSON object of strings.
        attributes = cast("dict[str, str]", client["attributes"])
        limits = dict.fromkeys(CLIENT_SESSION_LIMITS, seconds)
        self._http.put(
            f"/clients/{client['id']}",
            json={**client, "attributes": {**attributes, **limits}},
        ).raise_for_status()

    def _sign_in_again(self) -> None:
        """The administrator's token lives for a minute."""
        self._http.close()
        self._http = self._sign_in()

    def clean_up(self) -> None:
        """Delete what this made. A restart of the stack can outlast the token."""
        self._sign_in_again()
        for path in reversed(self._made):
            self._http.delete(path).raise_for_status()
        self._http.close()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unverified_claims(token: str) -> dict[str, object]:
    """Read without checking: only to see what Keycloak put in it."""
    payload = token.split(".")[1]
    claims: dict[str, object] = json.loads(
        base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    )
    return claims


def new_browser() -> httpx2.Client:
    """It follows no redirect. It keeps Keycloak's cookies and sends the ``Secure``
    ones over plain HTTP too, as a browser does to ``http://localhost``."""
    policy = DefaultCookiePolicy(secure_protocols=("http", "https"))
    return httpx2.Client(
        cookies=CookieJar(policy), follow_redirects=False, timeout=FIRST_ANSWER_TIMEOUT
    )


@dataclass(frozen=True)
class CodeRequest:
    """A client's request for a code, and Keycloak's answer: its page, or a redirect."""

    client: SignInClient
    verifier: str = field(repr=False)
    state: str
    # Its address can hold a code.
    answer: httpx2.Response = field(repr=False)


def ask_for_code(
    stack: Stack, browser: httpx2.Client, client: SignInClient
) -> CodeRequest:
    verifier = secrets.token_urlsafe(48)
    state = secrets.token_urlsafe(16)
    answer = browser.get(
        f"{stack.issuer}/protocol/openid-connect/auth",
        params={
            "client_id": client.client_id,
            "redirect_uri": client.redirect_uri,
            "response_type": "code",
            "scope": client.scope,
            "state": state,
            "code_challenge": _b64url(hashlib.sha256(verifier.encode()).digest()),
            "code_challenge_method": "S256",
            "response_mode": client.response_mode,
        },
    )
    return CodeRequest(client, verifier, state, answer)


@dataclass(frozen=True)
class LoginPage:
    action: str
    request: CodeRequest
    # Secure cookies, which httpx sends only over HTTPS, unlike a browser on localhost.
    cookies: str = field(repr=False)

    def submit(
        self, browser: httpx2.Client, username: str, password: str
    ) -> httpx2.Response:
        return browser.post(
            self.action,
            data={"username": username, "password": password},
            headers={"Cookie": self.cookies},
        )


def login_page(
    stack: Stack, browser: httpx2.Client, client: SignInClient | None = None
) -> LoginPage:
    """Keycloak's sign-in page for ``client``, by default the documentation's."""
    request = ask_for_code(stack, browser, client or swagger_client(stack))
    page = request.answer
    assert page.status_code == 200, page.text
    form = LOGIN_FORM.search(page.text)
    assert form is not None, "no sign-in form on Keycloak's page"
    cookies = SimpleCookie()
    for header in page.headers.get_list("set-cookie"):
        cookies.load(header)
    return LoginPage(
        action=html.unescape(form[1]),
        request=request,
        cookies="; ".join(f"{name}={morsel.value}" for name, morsel in cookies.items()),
    )


def code_in(request: CodeRequest, answer: httpx2.Response) -> str:
    """The code in Keycloak's redirect, in the part of the address that the client
    asked for and in no other."""
    assert answer.status_code == 302, answer.text
    location = urlsplit(answer.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == (
        request.client.redirect_uri
    )
    parts = {"query": parse_qs(location.query), "fragment": parse_qs(location.fragment)}
    given = parts.pop(request.client.response_mode)
    [other] = parts.values()
    # A boolean, so a failure never prints the code itself.
    code_elsewhere = "code" in other
    assert not code_elsewhere
    assert given["state"] == [request.state]
    return given["code"][0]


def exchange(
    stack: Stack, request: CodeRequest, answer: httpx2.Response
) -> httpx2.Response:
    """Exchange the code in ``answer``, Keycloak's redirect, for tokens."""
    client = request.client
    return httpx2.post(
        f"{stack.issuer}/protocol/openid-connect/token",
        data={
            "grant_type": "authorization_code",
            "code": code_in(request, answer),
            "redirect_uri": client.redirect_uri,
            "code_verifier": request.verifier,
            **client.credentials,
        },
        timeout=FIRST_ANSWER_TIMEOUT,
    )


def tokens_for(stack: Stack, request: CodeRequest, answer: httpx2.Response) -> Tokens:
    token = exchange(stack, request, answer)
    assert token.status_code == 200, token.text
    body = token.json()
    return Tokens(body["access_token"], body["refresh_token"], body["id_token"])


def sign_in_with(
    browser: httpx2.Client,
    stack: Stack,
    person: Person,
    client: SignInClient | None = None,
) -> Tokens:
    page = login_page(stack, browser, client)
    answer = page.submit(browser, person.username, person.password)
    return tokens_for(stack, page.request, answer)


def sign_in(stack: Stack, person: Person, client: SignInClient | None = None) -> Tokens:
    """Sign in with the password, in a browser of its own."""
    with new_browser() as browser:
        return sign_in_with(browser, stack, person, client)


def me(stack: Stack, token: str) -> httpx2.Response:
    return httpx2.get(
        f"{stack.api_url}{ME}",
        headers={"Authorization": f"Bearer {token}"},
        timeout=FIRST_ANSWER_TIMEOUT,
    )

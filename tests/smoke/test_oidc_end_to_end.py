"""Sign-in through Keycloak, end to end, against the running Compose stack
(docs/testing.md#end-to-end-tests-with-keycloak).

A failing ``assert`` prints the arguments of every call inside it, and CI keeps
the log. So a call that takes a token or a code runs before the ``assert``, and
the ``assert`` compares only its plain result.

People sign in at Keycloak's own login page with the authorization code flow and
PKCE, as the API documentation does, and call the API with the access token they
get. A service signs in with client credentials. Nothing is mocked: the realm is
the one deploy/keycloak/import/portled-realm.json defines.

The test makes its own people and clients through Keycloak's admin API, signed
in as the bootstrap administrator, and deletes them afterwards. The Portled users
they provisioned stay, so run it on a throwaway Compose project, with the
commands in docs/testing.md#end-to-end-tests-with-keycloak: they start it only
once that project is up and ready, and remove the project's volumes after it.
"""

import base64
import hashlib
import html
import json
import os
import re
import secrets
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

pytestmark = pytest.mark.smoke

ME = "/api/v1/auth/me"
REALM = "portled"
SWAGGER_CLIENT = "portled-swagger"
USER_ROLE = "portled-user"
# The sign-in form of Keycloak's login theme.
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

    @property
    def issuer(self) -> str:
        return f"{self.keycloak_url}/realms/{REALM}"

    @property
    def redirect_uri(self) -> str:
        """The documentation client's one redirect URI."""
        return f"{self.api_url}/docs/oauth2-redirect"


@dataclass(frozen=True)
class Person:
    user_id: str
    username: str
    password: str = field(repr=False)


@dataclass(frozen=True)
class Tokens:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    id_token: str = field(repr=False)


class KeycloakAdmin:
    """Keycloak's admin REST API, as the bootstrap administrator. Test set-up
    only: the application never calls it."""

    def __init__(self, stack: Stack, password: str) -> None:
        token = httpx2.post(
            f"{stack.keycloak_url}/realms/master/protocol/openid-connect/token",
            data={
                "grant_type": "password",
                "client_id": "admin-cli",
                "username": "admin",
                "password": password,
            },
        )
        token.raise_for_status()
        self._http = httpx2.Client(
            base_url=f"{stack.keycloak_url}/admin/realms/{REALM}",
            headers={"Authorization": f"Bearer {token.json()['access_token']}"},
        )
        self._made: list[str] = []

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
        """A confidential client with a service account, as a machine that calls
        the API would have, with ``roles`` granted to the account. Returns its ID
        and secret."""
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
                # The same mappers as the realm's clients, so its tokens look
                # like a person's in every way the API reads but the client.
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

    def clean_up(self) -> None:
        for path in reversed(self._made):
            self._http.delete(path)
        self._http.close()


@pytest.fixture(scope="module")
def stack() -> Stack:
    return Stack(
        api_url=required("PORTLED_SMOKE_BASE_URL").rstrip("/"),
        keycloak_url=required("PORTLED_SMOKE_KEYCLOAK_URL").rstrip("/"),
    )


@pytest.fixture(scope="module")
def admin(stack: Stack) -> Iterator[KeycloakAdmin]:
    admin = KeycloakAdmin(stack, required("PORTLED_SMOKE_KEYCLOAK_ADMIN_PASSWORD"))
    yield admin
    admin.clean_up()


@pytest.fixture(scope="module")
def alice(admin: KeycloakAdmin) -> Person:
    return admin.add_person("alice")


@pytest.fixture(scope="module")
def boris(admin: KeycloakAdmin) -> Person:
    return admin.add_person("boris")


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


@dataclass(frozen=True)
class LoginPage:
    """Keycloak's sign-in form, as the documentation opens it."""

    action: str
    verifier: str = field(repr=False)
    state: str
    # Keycloak's session cookies, which are Secure. A browser sends them to
    # http://localhost, a secure context, but httpx sends them only over HTTPS.
    cookies: str = field(repr=False)

    def submit(
        self, browser: httpx2.Client, username: str, password: str
    ) -> httpx2.Response:
        return browser.post(
            self.action,
            data={"username": username, "password": password},
            headers={"Cookie": self.cookies},
        )


def login_page(stack: Stack, browser: httpx2.Client) -> LoginPage:
    """Open Keycloak's sign-in page with a new PKCE verifier and state."""
    verifier = secrets.token_urlsafe(48)
    state = secrets.token_urlsafe(16)
    page = browser.get(
        f"{stack.issuer}/protocol/openid-connect/auth",
        params={
            "client_id": SWAGGER_CLIENT,
            "redirect_uri": stack.redirect_uri,
            "response_type": "code",
            "scope": "openid",
            "state": state,
            "code_challenge": _b64url(hashlib.sha256(verifier.encode()).digest()),
            "code_challenge_method": "S256",
            # As /docs asks: the code comes back in the fragment, which never
            # reaches a server.
            "response_mode": "fragment",
        },
    )
    assert page.status_code == 200, page.text
    form = LOGIN_FORM.search(page.text)
    assert form is not None, "no sign-in form on Keycloak's page"
    cookies = SimpleCookie()
    for header in page.headers.get_list("set-cookie"):
        cookies.load(header)
    return LoginPage(
        action=html.unescape(form[1]),
        verifier=verifier,
        state=state,
        cookies="; ".join(f"{name}={morsel.value}" for name, morsel in cookies.items()),
    )


def sign_in(stack: Stack, person: Person) -> Tokens:
    """The authorization code flow with PKCE, through Keycloak's own form."""
    with httpx2.Client(follow_redirects=False) as browser:
        page = login_page(stack, browser)
        answer = page.submit(browser, person.username, person.password)
        assert answer.status_code == 302, answer.text
        location = urlsplit(answer.headers["location"])
        assert f"{location.scheme}://{location.netloc}{location.path}" == (
            stack.redirect_uri
        )
        # A boolean, so a failure never prints the code itself.
        code_in_query = "code" in parse_qs(location.query)
        assert not code_in_query
        query = parse_qs(location.fragment)
        assert query["state"] == [page.state]
        token = browser.post(
            f"{stack.issuer}/protocol/openid-connect/token",
            data={
                "grant_type": "authorization_code",
                "client_id": SWAGGER_CLIENT,
                "code": query["code"][0],
                "redirect_uri": stack.redirect_uri,
                "code_verifier": page.verifier,
            },
        )
    assert token.status_code == 200, token.text
    body = token.json()
    return Tokens(body["access_token"], body["refresh_token"], body["id_token"])


def refresh(stack: Stack, refresh_token: str) -> httpx2.Response:
    return httpx2.post(
        f"{stack.issuer}/protocol/openid-connect/token",
        data={
            "grant_type": "refresh_token",
            "client_id": SWAGGER_CLIENT,
            "refresh_token": refresh_token,
        },
    )


def me(stack: Stack, token: str) -> httpx2.Response:
    return httpx2.get(
        f"{stack.api_url}{ME}", headers={"Authorization": f"Bearer {token}"}
    )


def unverified_claims(token: str) -> dict[str, object]:
    """The token's payload, read without checking it: only to see what Keycloak
    put in it."""
    payload = token.split(".")[1]
    claims: dict[str, object] = json.loads(
        base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    )
    return claims


def reason(response: httpx2.Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["reason"]


def test_a_person_signs_in_with_pkce_and_reaches_their_own_user(
    stack: Stack, alice: Person
) -> None:
    tokens = sign_in(stack, alice)

    response = me(stack, tokens.access_token)

    assert response.status_code == 200, response.text
    assert response.json()["issuer"] == stack.issuer
    assert response.json()["subject"] == alice.user_id


def test_every_sign_in_of_one_person_reaches_the_same_user(
    stack: Stack, alice: Person
) -> None:
    first = me(stack, sign_in(stack, alice).access_token).json()["id"]
    second = me(stack, sign_in(stack, alice).access_token).json()["id"]

    assert first == second


def test_two_people_get_two_users_and_each_sees_only_their_own(
    stack: Stack, alice: Person, boris: Person
) -> None:
    alices = me(stack, sign_in(stack, alice).access_token).json()
    boriss = me(stack, sign_in(stack, boris).access_token).json()

    assert alices["id"] != boriss["id"]
    assert (alices["subject"], boriss["subject"]) == (alice.user_id, boris.user_id)


def test_a_wrong_password_gets_no_authorization_code(
    stack: Stack, admin: KeycloakAdmin
) -> None:
    person = admin.add_person("mallory")
    with httpx2.Client(follow_redirects=False) as browser:
        page = login_page(stack, browser)

        answer = page.submit(browser, person.username, "not-the-password")

    # Keycloak shows its form again instead of redirecting with a code.
    assert answer.status_code == 200
    assert "location" not in answer.headers


def test_a_request_without_a_token_gets_401(stack: Stack) -> None:
    response = httpx2.get(f"{stack.api_url}{ME}")

    assert reason(response) == (401, "not_authenticated")


def test_a_tampered_access_token_gets_401(stack: Stack, alice: Person) -> None:
    header, payload, signature = sign_in(stack, alice).access_token.split(".")
    tampered = ".".join([header, payload, signature[:-4] + "AAAA"])

    refusal = reason(me(stack, tampered))

    assert refusal == (401, "invalid_token")


def test_the_id_token_is_not_accepted_as_an_access_token(
    stack: Stack, alice: Person
) -> None:
    refusal = reason(me(stack, sign_in(stack, alice).id_token))

    assert refusal == (401, "invalid_token")


def test_a_token_of_another_realm_gets_401(stack: Stack, admin: KeycloakAdmin) -> None:
    master_token = httpx2.post(
        f"{stack.keycloak_url}/realms/master/protocol/openid-connect/token",
        data={
            "grant_type": "password",
            "client_id": "admin-cli",
            "username": "admin",
            "password": required("PORTLED_SMOKE_KEYCLOAK_ADMIN_PASSWORD"),
        },
    ).json()["access_token"]

    refusal = reason(me(stack, master_token))

    assert refusal == (401, "invalid_token")


def test_a_person_without_the_portled_role_gets_403(
    stack: Stack, admin: KeycloakAdmin
) -> None:
    person = admin.add_person("carol", roles=())

    response = me(stack, sign_in(stack, person).access_token)

    assert reason(response) == (403, "access_denied")


@pytest.mark.parametrize("roles", [(), (USER_ROLE,)], ids=["no-role", "user-role"])
def test_a_service_account_never_becomes_a_user(
    stack: Stack, admin: KeycloakAdmin, roles: tuple[str, ...]
) -> None:
    """Client credentials give a valid access token for the API, but no person.
    The API refuses it and provisions no user, even when the service account
    holds the portled-user role."""
    client_id, secret = admin.add_service(roles)
    token = httpx2.post(
        f"{stack.issuer}/protocol/openid-connect/token",
        data={"grant_type": "client_credentials"},
        auth=(client_id, secret),
    )
    assert token.status_code == 200, token.text
    access_token = token.json()["access_token"]
    claims = unverified_claims(access_token)
    # The token names the service's own client. With the role granted, it also
    # carries portled-user, so only the client check can refuse it.
    assert claims["azp"] == client_id
    token_roles = claims.get("roles", [])
    assert isinstance(token_roles, list)
    assert (USER_ROLE in token_roles) == (USER_ROLE in roles)

    refusal = reason(me(stack, access_token))

    assert refusal == (403, "access_denied")


def test_a_refresh_token_is_rotated_and_works_only_once(
    stack: Stack, alice: Person
) -> None:
    tokens = sign_in(stack, alice)

    renewed = refresh(stack, tokens.refresh_token)
    replayed = refresh(stack, tokens.refresh_token)

    assert renewed.status_code == 200, renewed.text
    rotated = renewed.json()["refresh_token"] != tokens.refresh_token
    renewed_access = me(stack, renewed.json()["access_token"]).status_code
    assert rotated
    assert renewed_access == 200
    assert (replayed.status_code, replayed.json()["error"]) == (400, "invalid_grant")


def test_disabling_a_person_in_keycloak_stops_new_tokens_but_not_the_current_one(
    stack: Stack, admin: KeycloakAdmin
) -> None:
    """Tokens are checked locally, so an access token that was issued keeps
    working until it expires, five minutes at most. `users disable` ends access
    at once (docs/security.md#revocation)."""
    person = admin.add_person("dora")
    tokens = sign_in(stack, person)

    admin.disable(person)

    refreshed = refresh(stack, tokens.refresh_token).status_code
    still_valid = me(stack, tokens.access_token).status_code

    assert refreshed == 400
    assert still_valid == 200


def test_the_documentation_can_sign_in_from_its_own_origin(stack: Stack) -> None:
    """Swagger UI reads the discovery document and calls the token endpoint
    from the browser, so Keycloak must allow the API's origin."""
    page = httpx2.get(f"{stack.api_url}/docs")
    discovery = httpx2.get(
        f"{stack.issuer}/.well-known/openid-configuration",
        headers={"Origin": stack.api_url},
    )

    assert f'"clientId": "{SWAGGER_CLIENT}"' in page.text
    assert discovery.headers["access-control-allow-origin"] == stack.api_url

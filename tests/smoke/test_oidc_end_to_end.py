"""Sign-in through Keycloak, end to end, against a throwaway Compose stack.

A failing ``assert`` prints every call inside it, and CI keeps the log, so calls
that take a token or a code run before the ``assert``. Users provisioned here
stay: run it as docs/testing.md#end-to-end-tests-with-keycloak says.
"""

import base64
import json
import secrets
import subprocess
from collections.abc import Iterator

import httpx2
import pytest

from support.keycloak import (
    ME,
    SWAGGER_CLIENT,
    USER_ROLE,
    KeycloakAdmin,
    Person,
    Stack,
    login_page,
    me,
    required,
    sign_in,
    stack_under_test,
)

pytestmark = pytest.mark.smoke

IMPORTS = "/api/v1/imports"
EXTRACTOR_CLIENT = "portled-doc-extractor"
EXTRACTOR_ROLE = "portled-extractor"
# The image objectstore-init runs, so the stack has already pulled it.
PROBE_IMAGE = "python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604"
STATEMENT = b"date,amount\n2026-11-30,20.00\n"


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
def boris(admin: KeycloakAdmin) -> Person:
    return admin.add_person("boris")


def refresh(stack: Stack, refresh_token: str) -> httpx2.Response:
    return httpx2.post(
        f"{stack.issuer}/protocol/openid-connect/token",
        data={
            "grant_type": "refresh_token",
            "client_id": SWAGGER_CLIENT,
            "refresh_token": refresh_token,
        },
    )


def unverified_claims(token: str) -> dict[str, object]:
    """Read without checking: only to see what Keycloak put in it."""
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
    client_id, secret = admin.add_service(roles)
    token = httpx2.post(
        f"{stack.issuer}/protocol/openid-connect/token",
        data={"grant_type": "client_credentials"},
        auth=(client_id, secret),
    )
    assert token.status_code == 200, token.text
    access_token = token.json()["access_token"]
    claims = unverified_claims(access_token)
    # With the role granted, only the client check can refuse it.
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
    """Tokens are checked locally, so an issued one works until it expires."""
    person = admin.add_person("dora")
    tokens = sign_in(stack, person)

    admin.disable(person)

    refreshed = refresh(stack, tokens.refresh_token).status_code
    still_valid = me(stack, tokens.access_token).status_code

    assert refreshed == 400
    assert still_valid == 200


def test_the_documentation_can_sign_in_from_its_own_origin(stack: Stack) -> None:
    """Swagger UI calls Keycloak from the browser, which must allow its origin."""
    page = httpx2.get(f"{stack.api_url}/docs")
    discovery = httpx2.get(
        f"{stack.issuer}/.well-known/openid-configuration",
        headers={"Origin": stack.api_url},
    )

    assert f'"clientId": "{SWAGGER_CLIENT}"' in page.text
    assert discovery.headers["access-control-allow-origin"] == stack.api_url


def test_an_upload_and_its_download_work_on_the_read_only_root_filesystem(
    stack: Stack, alice: Person
) -> None:
    """Each spools the file. The A15 smoke test checks that the root is read-only."""
    original = b"date,amount\n2026-11-29,10.00\n"
    bearer = {"Authorization": f"Bearer {sign_in(stack, alice).access_token}"}

    upload = httpx2.post(
        f"{stack.api_url}{IMPORTS}",
        files={"file": ("spooled.csv", original)},
        headers=bearer,
    )
    assert upload.status_code == 202, upload.text
    download = httpx2.get(
        f"{stack.api_url}{IMPORTS}/{upload.json()['import_id']}/file", headers=bearer
    )

    assert (download.status_code, download.content) == (200, original)


def test_the_realm_gives_the_extractor_a_confidential_client_and_only_its_role(
    admin: KeycloakAdmin,
) -> None:
    """The import holds no secret: Keycloak generated the one it has."""
    client = admin.client(EXTRACTOR_CLIENT)
    grants = {
        name: client[name]
        for name in (
            "publicClient",
            "serviceAccountsEnabled",
            "standardFlowEnabled",
            "implicitFlowEnabled",
            "directAccessGrantsEnabled",
        )
    }

    assert grants == {
        "publicClient": False,
        "serviceAccountsEnabled": True,
        "standardFlowEnabled": False,
        "implicitFlowEnabled": False,
        "directAccessGrantsEnabled": False,
    }
    assert admin.service_account_roles(EXTRACTOR_CLIENT) == [EXTRACTOR_ROLE]
    # A boolean, so a failure never prints the secret.
    long_enough = len(admin.client_secret(EXTRACTOR_CLIENT)) >= 32
    assert long_enough


def test_a_wrong_extractor_secret_gets_no_token(stack: Stack) -> None:
    response = httpx2.post(
        f"{stack.issuer}/protocol/openid-connect/token",
        data={
            "grant_type": "client_credentials",
            "client_id": EXTRACTOR_CLIENT,
            "client_secret": secrets.token_urlsafe(32),
        },
    )

    assert response.status_code == 401


# Runs in a container on the shared network, as the extractor does. Its input, the
# secret among it, arrives on stdin. It prints statuses and claims, never a token,
# the secret or a presigned URL.
PROBE = r"""
import base64, hashlib, json, sys, urllib.error, urllib.parse, urllib.request

given = json.load(sys.stdin)


def call(method, url, headers=None, data=None):
    request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def part(token, index):
    piece = token.split(".")[index]
    return json.loads(base64.urlsafe_b64decode(piece + "=" * (-len(piece) % 4)))


form = urllib.parse.urlencode({
    "grant_type": "client_credentials",
    "client_id": given["client_id"],
    "client_secret": given["client_secret"],
}).encode()
status, body = call(
    "POST",
    "http://portled-keycloak:8080/realms/portled/protocol/openid-connect/token",
    {"Content-Type": "application/x-www-form-urlencoded"},
    form,
)
result = {"token": status}
if status == 200:
    token = json.loads(body)["access_token"]
    result["typ"] = part(token, 0)["typ"]
    claims = part(token, 1)
    result["claims"] = {name: claims.get(name) for name in ("azp", "aud", "roles")}
    bearer = {"Authorization": "Bearer " + token}
    status, body = call(
        "POST",
        "http://portled-api:8000/internal/v1/jobs/claim",
        {**bearer, "Content-Type": "application/json", "Portled-Contract-Version": "1.0"},
        json.dumps(given["claim"]).encode(),
    )
    result["claim"] = status
    if status == 200:
        document = json.loads(body)["document"]
        status, original = call("GET", document["download"]["url"])
        result["download"] = status
        result["original_matches"] = (
            len(original) == document["size_bytes"]
            and hashlib.sha256(original).hexdigest() == document["sha256"]
        )
    status, body = call("GET", "http://portled-api:8000/api/v1/auth/me", bearer)
    result["me"] = [status, json.loads(body).get("error", {}).get("reason")]
print(json.dumps(result))
"""


def on_the_link_network(stack: Stack, given: dict[str, object]) -> dict[str, object]:
    ran = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--interactive",
            f"--network={stack.link_network}",
            PROBE_IMAGE,
            "python",
            "-I",
            "-c",
            PROBE,
        ],
        input=json.dumps(given).encode(),
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert ran.returncode == 0, ran.stderr.decode()
    result: dict[str, object] = json.loads(ran.stdout)
    return result


def test_the_extractor_claims_over_the_shared_network_and_reaches_no_user(
    stack: Stack, admin: KeycloakAdmin, alice: Person
) -> None:
    """As on one PC: Keycloak, the API and the store by their names on the shared
    network, over local HTTP."""
    upload = httpx2.post(
        f"{stack.api_url}{IMPORTS}",
        files={"file": ("statement.csv", STATEMENT)},
        headers={"Authorization": f"Bearer {sign_in(stack, alice).access_token}"},
    )
    assert upload.status_code == 202, upload.text
    given: dict[str, object] = {
        "client_id": EXTRACTOR_CLIENT,
        "client_secret": admin.client_secret(EXTRACTOR_CLIENT),
        "claim": {
            "job_types": ["document_extraction"],
            "extractor": {
                "instance_id": "smoke-probe",
                "extractor_version": "1.0.0",
                "reader_version": "1",
                "chunking_version": "1",
                "schema_version": "1",
                "instruction_version": "1",
                "model_identifier": "controlled",
                "inference_location": "local",
            },
        },
    }

    result = on_the_link_network(stack, given)

    assert result == {
        "token": 200,
        "typ": "at+jwt",
        "claims": {
            "azp": EXTRACTOR_CLIENT,
            "aud": "portled-api",
            "roles": [EXTRACTOR_ROLE],
        },
        "claim": 200,
        "download": 200,
        "original_matches": True,
        "me": [403, "access_denied"],
    }

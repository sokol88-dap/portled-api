"""Who a request comes from: the Bearer access token, checked locally, then the
role and the local user (docs/security.md#identity-and-access).

``GET /api/v1/auth/me`` is the protected resource. Every financial endpoint uses
the same dependency.
"""

from typing import TYPE_CHECKING
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient

from src.auth import repository
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import IdentityProvider, SigningKey

ME = "/api/v1/auth/me"
INVALID_TOKEN = (401, "invalid_token", 'Bearer error="invalid_token"')


def refusal(response: httpx2.Response) -> tuple[int, str, str | None]:
    """The status, the reason and the ``WWW-Authenticate`` challenge."""
    return (
        response.status_code,
        response.json()["error"]["reason"],
        response.headers.get("www-authenticate"),
    )


def with_token(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def is_provisioned(uow: UnitOfWork, issuer: str, subject: str) -> bool:
    async with uow.system_transaction() as session:
        return await repository.find_user(session, issuer, subject) is not None


def test_a_valid_token_reaches_the_identitys_user(
    client: TestClient, identity_provider: IdentityProvider
) -> None:
    response = client.get(ME, headers=identity_provider.bearer("alice-subject"))

    assert response.status_code == 200
    me = response.json()
    assert (me["issuer"], me["subject"]) == (identity_provider.issuer, "alice-subject")
    # Who is signed in depends on the token, so no cache may keep the answer.
    assert response.headers["cache-control"] == "no-store"


def test_without_an_authorization_header_the_answer_is_401(client: TestClient) -> None:
    assert refusal(client.get(ME)) == (401, "not_authenticated", "Bearer")


@pytest.mark.parametrize(
    "authorization",
    ["", "Bearer", "Bearer ", "Basic YWxpY2U6czNjcmV0", "Token abc", "Bearer-ish x"],
    ids=["empty", "no-token", "blank-token", "basic", "other-scheme", "lookalike"],
)
def test_any_other_authorization_is_an_invalid_token(
    client: TestClient, authorization: str
) -> None:
    response = client.get(ME, headers={"Authorization": authorization})

    assert refusal(response) == INVALID_TOKEN


def test_the_bearer_scheme_is_matched_without_regard_to_case(
    client: TestClient, identity_provider: IdentityProvider
) -> None:
    token = identity_provider.access_token()

    response = client.get(ME, headers={"Authorization": f"BEARER {token}"})

    assert response.status_code == 200


@pytest.mark.parametrize(
    ("headers", "claims"),
    [
        (None, {"exp": 1_700_000_000, "iat": 1_699_999_700}),
        (None, {"aud": "account"}),
        (None, {"iss": "https://elsewhere.example/realms/portled"}),
        ({"typ": "JWT"}, {"typ": "ID", "aud": "portled-swagger"}),
    ],
    ids=["expired", "wrong-audience", "wrong-issuer", "id-token"],
)
async def test_an_invalid_token_gets_401_and_provisions_no_one(
    client: TestClient,
    identity_provider: IdentityProvider,
    api_uow: UnitOfWork,
    headers: dict[str, object] | None,
    claims: dict[str, object],
) -> None:
    token = identity_provider.access_token(
        "rejected-subject", headers=headers, claims=claims
    )

    response = client.get(ME, headers=with_token(token))

    assert refusal(response) == INVALID_TOKEN
    assert not await is_provisioned(
        api_uow, identity_provider.issuer, "rejected-subject"
    )


def test_a_token_signed_by_an_unknown_key_gets_401(
    client: TestClient,
    identity_provider: IdentityProvider,
    unpublished_key: SigningKey,
) -> None:
    token = identity_provider.access_token(key=unpublished_key)

    assert refusal(client.get(ME, headers=with_token(token))) == INVALID_TOKEN


def test_the_401_never_says_why_the_token_is_invalid(
    client: TestClient, identity_provider: IdentityProvider
) -> None:
    expired = identity_provider.access_token(claims={"exp": 1_700_000_000})
    foreign = identity_provider.access_token(claims={"aud": "account"})

    bodies = [client.get(ME, headers=with_token(t)).json() for t in (expired, foreign)]

    assert bodies[0] == bodies[1]


@pytest.mark.parametrize(
    "roles",
    [[], ["offline_access", "uma_authorization"], ["realm-admin", "admin"]],
    ids=["no-roles", "default-roles", "administrator-roles"],
)
async def test_an_identity_without_the_portled_role_gets_403_and_provisions_no_one(
    client: TestClient,
    identity_provider: IdentityProvider,
    api_uow: UnitOfWork,
    roles: list[str],
) -> None:
    """A valid token alone never opens Portled, and no administrator role stands
    in for the one Portled requires."""
    response = client.get(
        ME, headers=identity_provider.bearer("roleless-subject", roles=roles)
    )

    assert refusal(response) == (
        403,
        "access_denied",
        'Bearer error="insufficient_scope"',
    )
    assert not await is_provisioned(
        api_uow, identity_provider.issuer, "roleless-subject"
    )


@pytest.mark.parametrize(
    "client_claims",
    [{"azp": "nightly-export"}, {"client_id": "nightly-export", "azp": "x"}],
    ids=["azp", "client-id"],
)
async def test_a_service_never_becomes_a_user_even_with_the_portled_role(
    client: TestClient,
    identity_provider: IdentityProvider,
    api_uow: UnitOfWork,
    client_claims: dict[str, object],
) -> None:
    """Machine-to-machine tokens come from a client that doesn't act for a
    person, so they never reach or provision a user, whatever their roles."""
    token = identity_provider.access_token("service-subject", claims=client_claims)

    response = client.get(ME, headers=with_token(token))

    assert refusal(response) == (
        403,
        "access_denied",
        'Bearer error="insufficient_scope"',
    )
    assert not await is_provisioned(
        api_uow, identity_provider.issuer, "service-subject"
    )


def test_a_token_that_names_no_client_gets_403(
    client: TestClient, identity_provider: IdentityProvider
) -> None:
    token = identity_provider.access_token(omit=["azp"])

    assert refusal(client.get(ME, headers=with_token(token)))[:2] == (
        403,
        "access_denied",
    )


def test_each_user_client_reaches_the_user(
    client: TestClient, identity_provider: IdentityProvider
) -> None:
    owners = {
        client.get(
            ME,
            headers=with_token(
                identity_provider.access_token("alice-subject", claims={"azp": azp})
            ),
        ).json()["id"]
        for azp in ("portled-swagger", "portled-cli")
    }

    assert len(owners) == 1


async def test_a_disabled_user_gets_403_with_a_token_that_has_not_expired(
    client: TestClient, identity_provider: IdentityProvider, api_uow: UnitOfWork
) -> None:
    token = identity_provider.access_token("alice-subject")
    owner = OwnerId(UUID(client.get(ME, headers=with_token(token)).json()["id"]))

    async with api_uow.owner_transaction(owner) as session:
        await repository.disable_user(session)
    response = client.get(ME, headers=with_token(token))

    assert refusal(response) == (403, "account_disabled", None)


async def test_a_disabled_users_refusal_is_logged_with_its_reason(
    client: TestClient,
    identity_provider: IdentityProvider,
    api_uow: UnitOfWork,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """So an operator can see that ``users disable`` took effect."""
    token = identity_provider.access_token("boris-subject")
    owner = OwnerId(UUID(client.get(ME, headers=with_token(token)).json()["id"]))
    async with api_uow.owner_transaction(owner) as session:
        await repository.disable_user(session)

    with caplog.at_level("INFO", logger="src.auth"):
        client.get(ME, headers=with_token(token))

    assert [
        (record.getMessage(), getattr(record, "reason", None))
        for record in caplog.records
        if record.name == "src.auth.dependencies"
    ] == [("auth.access_denied", "account_disabled")]


def test_the_api_refuses_tokens_while_their_keys_cannot_be_fetched(
    client: TestClient, identity_provider: IdentityProvider
) -> None:
    identity_provider.available = False

    response = client.get(ME, headers=identity_provider.bearer())

    assert (response.status_code, response.json()["error"]["reason"]) == (
        503,
        "identity_provider_unavailable",
    )
    assert response.headers["retry-after"] == "30"


def test_each_refusal_is_logged_with_its_reason_and_never_the_token(
    client: TestClient,
    identity_provider: IdentityProvider,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The reasons operators troubleshoot with (docs/operations.md#troubleshooting-sign-in)."""
    expired = identity_provider.access_token(claims={"exp": 1_700_000_000})
    service = identity_provider.access_token(claims={"azp": "nightly-export"})
    roleless = identity_provider.access_token(roles=[])

    with caplog.at_level("INFO", logger="src.auth"):
        for token in (expired, service, roleless):
            client.get(ME, headers=with_token(token))

    logged = [
        (record.getMessage(), getattr(record, "reason", None))
        for record in caplog.records
        if record.name == "src.auth.dependencies"
    ]
    assert logged == [
        ("auth.token_rejected", "expired"),
        ("auth.access_denied", "not_a_user_client"),
        ("auth.access_denied", "missing_role"),
    ]
    assert not any(token in caplog.text for token in (expired, service, roleless))

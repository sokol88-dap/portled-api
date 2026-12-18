"""``service_caller_dependency``: only the extractor's client, with its role, reaches
``/internal/v1``, and its token never reaches a user
(docs/security.md#service-access)."""

import re
from collections.abc import Callable
from typing import TYPE_CHECKING
from uuid import uuid4

import httpx2
import pytest
from fastapi.testclient import TestClient

from src.auth import repository
from src.db.uow import UnitOfWork
from support.controlled_extractor import ControlledExtractor

if TYPE_CHECKING:
    from conftest import IdentityProvider, SigningKey

ME = "/api/v1/auth/me"
CLAIM = "/internal/v1/jobs/claim"
EXTRACTOR_ROLE = "portled-extractor"


def reason(response: httpx2.Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["reason"]


def denials(caplog: pytest.LogCaptureFixture) -> list[tuple[str, object]]:
    return [
        (record.getMessage(), getattr(record, "reason", None))
        for record in caplog.records
        if record.name == "src.auth.dependencies"
    ]


@pytest.mark.usefixtures("empty_queue")
def test_the_extractors_token_gets_in(
    client: TestClient, identity_provider: IdentityProvider
) -> None:
    response = ControlledExtractor(client, identity_provider.service_token()).claim()

    assert response.status_code == 204


type TokenOf = Callable[[IdentityProvider], str]


def a_persons(provider: IdentityProvider) -> str:
    return provider.access_token()


def a_persons_with_the_extractor_role(provider: IdentityProvider) -> str:
    return provider.access_token(roles=["portled-user", EXTRACTOR_ROLE])


def a_services_without_a_role(provider: IdentityProvider) -> str:
    return provider.service_token(roles=())


def a_services_with_the_user_role(provider: IdentityProvider) -> str:
    return provider.service_token(roles=["portled-user"])


def another_service_clients(provider: IdentityProvider) -> str:
    return provider.service_token("nightly-export")


REFUSED: dict[str, tuple[TokenOf, str]] = {
    "person": (a_persons, "not_a_service_client"),
    "person-with-the-extractor-role": (
        a_persons_with_the_extractor_role,
        "not_a_service_client",
    ),
    "service-without-a-role": (a_services_without_a_role, "missing_role"),
    "service-with-the-user-role": (a_services_with_the_user_role, "missing_role"),
    "another-service-client": (another_service_clients, "not_a_service_client"),
}


@pytest.mark.parametrize(("token_of", "logged"), REFUSED.values(), ids=REFUSED.keys())
def test_any_other_token_gets_403_with_its_log_reason(
    client: TestClient,
    identity_provider: IdentityProvider,
    caplog: pytest.LogCaptureFixture,
    token_of: TokenOf,
    logged: str,
) -> None:
    token = token_of(identity_provider)

    with caplog.at_level("INFO", logger="src.auth"):
        response = ControlledExtractor(client, token).claim()

    assert reason(response) == (403, "access_denied")
    assert denials(caplog) == [("auth.access_denied", logged)]
    assert token not in caplog.text


def test_no_token_gets_401(client: TestClient) -> None:
    response = client.post(CLAIM, json={}, headers={"Portled-Contract-Version": "1.0"})

    assert reason(response) == (401, "not_authenticated")
    assert response.headers["www-authenticate"] == "Bearer"


SERVICE_CLAIMS = {"azp": "portled-doc-extractor", "roles": [EXTRACTOR_ROLE]}


def signed_with_an_unpublished_key(provider: IdentityProvider, key: SigningKey) -> str:
    return provider.access_token(claims=SERVICE_CLAIMS, key=key)


def expired(provider: IdentityProvider, _key: SigningKey) -> str:
    return provider.access_token(claims={**SERVICE_CLAIMS, "exp": 1_700_000_000})


def for_another_api(provider: IdentityProvider, _key: SigningKey) -> str:
    return provider.access_token(claims={**SERVICE_CLAIMS, "aud": "another-api"})


@pytest.mark.parametrize(
    "token_of", [signed_with_an_unpublished_key, expired, for_another_api]
)
def test_a_bad_service_token_gets_401(
    client: TestClient,
    identity_provider: IdentityProvider,
    unpublished_key: SigningKey,
    token_of: Callable[[IdentityProvider, SigningKey], str],
) -> None:
    token = token_of(identity_provider, unpublished_key)

    response = ControlledExtractor(client, token).claim()

    assert reason(response) == (401, "invalid_token")


def test_while_the_keys_cannot_be_fetched_the_extractor_gets_503(
    client: TestClient, identity_provider: IdentityProvider
) -> None:
    token = identity_provider.service_token()
    identity_provider.available = False

    response = ControlledExtractor(client, token).claim()

    assert reason(response) == (503, "identity_provider_unavailable")


async def test_the_extractors_token_gets_403_at_the_user_api_and_provisions_no_one(
    client: TestClient, identity_provider: IdentityProvider, api_uow: UnitOfWork
) -> None:
    subject = "service-account-portled-doc-extractor"
    token = identity_provider.access_token(
        subject,
        roles=[EXTRACTOR_ROLE, "portled-user"],
        claims={"azp": "portled-doc-extractor", "client_id": "portled-doc-extractor"},
    )

    response = client.get(ME, headers={"Authorization": f"Bearer {token}"})

    assert reason(response) == (403, "access_denied")
    async with api_uow.system_transaction() as session:
        assert (
            await repository.find_user(session, identity_provider.issuer, subject)
            is None
        )


def concrete(path: str) -> str:
    """Any ID: a refusal comes before any lookup."""
    return re.sub(r"\{[^}]+\}", str(uuid4()), path)


def test_the_extractors_token_gets_403_at_every_user_operation(
    client: TestClient, identity_provider: IdentityProvider
) -> None:
    """Every operation the API publishes, which is every one but the internal ones:
    the person's check refuses the service's client before anything else runs."""
    headers = {"Authorization": f"Bearer {identity_provider.service_token()}"}
    paths: dict[str, dict[str, object]] = client.get("/openapi.json").json()["paths"]

    answers = {
        (method, path): reason(
            client.request(method.upper(), concrete(path), headers=headers)
        )
        for path, operations in paths.items()
        if path.startswith("/api/v1/")
        for method in operations
    }

    assert ("get", ME) in answers
    assert answers == dict.fromkeys(answers, (403, "access_denied"))

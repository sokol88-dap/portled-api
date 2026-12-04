"""The provider's signing keys, fetched over real HTTP through discovery
(docs/security.md#signing-keys).

The stand-in provider serves its documents from a local HTTP server, so these
tests see what the API asks for, and can rotate keys, slow the provider down or
take it offline. tests/smoke/test_oidc_end_to_end.py does the same against
Keycloak.
"""

import json
import time
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from src.auth.signing_keys import MAX_STALENESS, MIN_REFRESH_INTERVAL
from src.common.clock import FixedClock
from src.config import ApiSettings

if TYPE_CHECKING:
    from conftest import IdentityProvider, OpenClient, SigningKey

ME = "/api/v1/auth/me"
DISCOVERY = "/.well-known/openid-configuration"
JWKS = "/protocol/openid-connect/certs"
CACHE_LIFETIME = timedelta(seconds=300)


def status(client: TestClient, token: str) -> int:
    return client.get(ME, headers={"Authorization": f"Bearer {token}"}).status_code


def with_oidc(settings: ApiSettings, **changes: object) -> ApiSettings:
    return settings.model_copy(
        update={"oidc": settings.oidc.model_copy(update=changes)}
    )


def test_the_keys_are_fetched_through_discovery_once_and_reused(
    client: TestClient, identity_provider: IdentityProvider
) -> None:
    for _ in range(3):
        assert status(client, identity_provider.access_token()) == 200

    assert identity_provider.requests == [DISCOVERY, JWKS]


def test_the_keys_are_fetched_again_after_their_cache_lifetime(
    client: TestClient, identity_provider: IdentityProvider, clock: FixedClock
) -> None:
    status(client, identity_provider.access_token())

    clock.advance(CACHE_LIFETIME)
    status(client, identity_provider.access_token())

    assert identity_provider.requests == [DISCOVERY, JWKS, DISCOVERY, JWKS]


def test_after_a_rotation_tokens_of_the_new_and_the_old_key_both_pass(
    client: TestClient, identity_provider: IdentityProvider, clock: FixedClock
) -> None:
    old_key = identity_provider.signing_key
    old_token = identity_provider.access_token()
    assert status(client, old_token) == 200
    clock.advance(MIN_REFRESH_INTERVAL)

    new_key = identity_provider.rotate()

    # New material, not only a new ID: the old public key can't verify it.
    assert new_key.public_jwk()["n"] != old_key.public_jwk()["n"]
    assert status(client, identity_provider.access_token()) == 200
    assert status(client, old_token) == 200


def test_a_retired_key_stops_working_once_the_cache_is_refreshed(
    client: TestClient, identity_provider: IdentityProvider, clock: FixedClock
) -> None:
    old_key = identity_provider.signing_key
    old_token = identity_provider.access_token()
    assert status(client, old_token) == 200

    identity_provider.rotate()
    identity_provider.published.remove(old_key)
    clock.advance(CACHE_LIFETIME)

    assert status(client, old_token) == 401


def test_tokens_with_unknown_keys_cannot_make_the_api_flood_the_provider(
    client: TestClient,
    identity_provider: IdentityProvider,
    unpublished_key: SigningKey,
) -> None:
    status(client, identity_provider.access_token())

    statuses = {
        status(client, identity_provider.access_token(key=unpublished_key))
        for _ in range(20)
    }

    assert statuses == {401}
    # Only the first fetch: the clock never moved on to the next interval.
    assert identity_provider.requests == [DISCOVERY, JWKS]


def test_a_short_outage_is_bridged_by_the_cached_keys(
    client: TestClient, identity_provider: IdentityProvider, clock: FixedClock
) -> None:
    status(client, identity_provider.access_token())
    identity_provider.available = False

    clock.advance(CACHE_LIFETIME + MAX_STALENESS - timedelta(seconds=1))

    assert status(client, identity_provider.access_token()) == 200


def test_a_long_outage_makes_the_api_answer_503(
    client: TestClient, identity_provider: IdentityProvider, clock: FixedClock
) -> None:
    status(client, identity_provider.access_token())
    identity_provider.available = False

    clock.advance(CACHE_LIFETIME + MAX_STALENESS)

    assert status(client, identity_provider.access_token()) == 503


def test_after_an_outage_the_api_recovers_by_itself(
    client: TestClient, identity_provider: IdentityProvider, clock: FixedClock
) -> None:
    identity_provider.available = False
    assert status(client, identity_provider.access_token()) == 503

    identity_provider.available = True
    clock.advance(MIN_REFRESH_INTERVAL)

    assert status(client, identity_provider.access_token()) == 200


def test_a_provider_slower_than_the_timeout_counts_as_down(
    open_client: OpenClient,
    api_settings: ApiSettings,
    identity_provider: IdentityProvider,
) -> None:
    client = open_client(with_oidc(api_settings, http_timeout_seconds=1))
    identity_provider.delay = 1.5

    assert status(client, identity_provider.access_token()) == 503


def test_a_discovery_document_naming_another_issuer_is_not_trusted(
    client: TestClient, identity_provider: IdentityProvider
) -> None:
    identity_provider.discovery_changes["issuer"] = "http://127.0.0.1:1/elsewhere"

    assert status(client, identity_provider.access_token()) == 503
    assert identity_provider.requests == [DISCOVERY]


def test_a_missing_discovery_document_makes_the_api_answer_503(
    open_client: OpenClient,
    api_settings: ApiSettings,
    identity_provider: IdentityProvider,
) -> None:
    settings = with_oidc(
        api_settings, discovery_url=f"{identity_provider.issuer}/no-such-document"
    )

    assert status(open_client(settings), identity_provider.access_token()) == 503


def test_discovery_may_be_read_at_another_address_than_the_issuer(
    open_client: OpenClient,
    api_settings: ApiSettings,
    identity_provider: IdentityProvider,
) -> None:
    """As in Compose, where the API reads the document at the provider's service
    name, while tokens name the public issuer (docs/operations.md#identity-provider)."""
    other_address = identity_provider.issuer.replace("127.0.0.1", "localhost")
    settings = with_oidc(api_settings, discovery_url=f"{other_address}{DISCOVERY}")

    assert status(open_client(settings), identity_provider.access_token()) == 200


def test_a_redirect_is_never_followed(
    open_client: OpenClient,
    api_settings: ApiSettings,
    identity_provider: IdentityProvider,
) -> None:
    """The keys come only from the configured or discovered URLs, never from
    wherever a response points."""
    discovery = f"{identity_provider.issuer}{DISCOVERY}"
    identity_provider.raw_responses["moved"] = (302, {"Location": discovery}, b"")
    settings = with_oidc(
        api_settings, discovery_url=f"{identity_provider.issuer}/moved"
    )

    assert status(open_client(settings), identity_provider.access_token()) == 503
    assert identity_provider.requests == ["/moved"]


@pytest.mark.parametrize(
    "body",
    [b"<html>sign in</html>", b"{" + b" " * 1_048_576 + b"}"],
    ids=["not-json", "too-large"],
)
def test_a_discovery_document_that_is_not_usable_json_is_refused(
    open_client: OpenClient,
    api_settings: ApiSettings,
    identity_provider: IdentityProvider,
    body: bytes,
) -> None:
    identity_provider.raw_responses["odd"] = (200, {}, body)
    settings = with_oidc(api_settings, discovery_url=f"{identity_provider.issuer}/odd")

    assert status(open_client(settings), identity_provider.access_token()) == 503


@pytest.mark.parametrize(
    "jwks_uri",
    ["http://identity provider.example/certs", "http://127.0.0.1:not-a-port/certs"],
    ids=["space-in-host", "port"],
)
def test_a_discovered_jwks_uri_no_request_can_use_makes_the_api_answer_503(
    client: TestClient, identity_provider: IdentityProvider, jwks_uri: str
) -> None:
    identity_provider.discovery_changes["jwks_uri"] = jwks_uri

    assert status(client, identity_provider.access_token()) == 503


def test_a_jwks_with_no_signing_key_left_retires_the_old_one(
    client: TestClient, identity_provider: IdentityProvider, clock: FixedClock
) -> None:
    old_token = identity_provider.access_token()
    assert status(client, old_token) == 200

    identity_provider.published.clear()
    clock.advance(CACHE_LIFETIME)

    assert status(client, old_token) == 401


def test_a_response_cut_short_counts_as_an_outage(
    open_client: OpenClient,
    api_settings: ApiSettings,
    identity_provider: IdentityProvider,
) -> None:
    """The connection closes before the promised length: IncompleteRead, an
    HTTP error rather than an OSError."""
    identity_provider.raw_responses["cut"] = (
        200,
        {"Content-Length": "4096"},
        b'{"issuer": "',
    )
    settings = with_oidc(api_settings, discovery_url=f"{identity_provider.issuer}/cut")

    assert status(open_client(settings), identity_provider.access_token()) == 503


def test_a_provider_that_sends_slowly_is_cut_off_at_the_timeout(
    open_client: OpenClient,
    api_settings: ApiSettings,
    identity_provider: IdentityProvider,
) -> None:
    """Each byte arrives well within the timeout, but the whole document never
    would: the timeout bounds the whole request."""
    body = json.dumps(identity_provider.discovery()).encode()
    identity_provider.raw_responses["slow"] = (200, {}, body)
    identity_provider.drip = 0.05
    settings = with_oidc(
        api_settings,
        discovery_url=f"{identity_provider.issuer}/slow",
        http_timeout_seconds=1,
    )
    client = open_client(settings)

    started = time.monotonic()
    answer = status(client, identity_provider.access_token())
    took = time.monotonic() - started

    assert answer == 503
    # The body alone would take len(body) * 0.05 s, over 10 s.
    assert len(body) * identity_provider.drip > 10
    assert took < 3

"""The signing keys' cache: discovery, rotation, bounded refreshes and outages
(docs/security.md#signing-keys).

The provider's documents are handed over without a network, and time moves with
the ``FixedClock``. tests/integration/auth/test_jwks_over_http.py checks the
same rules over HTTP.
"""

import dataclasses
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from src.auth.signing_keys import (
    MAX_STALENESS,
    MIN_REFRESH_INTERVAL,
    IdentityProviderUnavailable,
    ProviderRequestFailed,
    SigningKeys,
    UnknownSigningKey,
    fetch_json,
    signing_keys,
)
from src.common.clock import FixedClock

if TYPE_CHECKING:
    from conftest import IdentityProvider, SigningKey

CACHE_LIFETIME = timedelta(minutes=5)


@pytest.fixture
def provider(offline_identity_provider: IdentityProvider) -> IdentityProvider:
    return offline_identity_provider


def discovery_url(provider: IdentityProvider) -> str:
    return f"{provider.issuer}/.well-known/openid-configuration"


def keys_of(provider: IdentityProvider, clock: FixedClock) -> SigningKeys:
    """The keys of ``provider``, fetched as the API fetches them. Each request
    is recorded in ``provider.requests``."""

    def fetch(url: str, _timeout: float) -> object:
        provider.requests.append(url)
        # A slow provider takes its time on the test's clock.
        clock.advance(timedelta(seconds=provider.delay))
        documents = {
            discovery_url(provider): provider.discovery,
            provider.jwks_uri: provider.jwks,
        }
        if not provider.available or url not in documents:
            raise ProviderRequestFailed("unreachable")
        return documents[url]()

    return SigningKeys(
        discovery_url=discovery_url(provider),
        issuer=provider.issuer,
        algorithms=["RS256"],
        cache_lifetime=CACHE_LIFETIME,
        timeout=5,
        clock=clock,
        fetch=fetch,
    )


@pytest.fixture
def keys(provider: IdentityProvider, clock: FixedClock) -> SigningKeys:
    return keys_of(provider, clock)


def fetches(provider: IdentityProvider) -> int:
    """How many times the keys were fetched: each fetch reads discovery first."""
    return provider.requests.count(discovery_url(provider))


def test_the_keys_are_found_through_discovery_and_then_kept(
    keys: SigningKeys, provider: IdentityProvider
) -> None:
    key_id = provider.signing_key.key_id

    first, second = keys.key(key_id), keys.key(key_id)

    assert first.key_id == second.key_id == key_id
    assert provider.requests == [discovery_url(provider), provider.jwks_uri]


def test_the_keys_are_fetched_again_once_their_cache_lifetime_ends(
    keys: SigningKeys, provider: IdentityProvider, clock: FixedClock
) -> None:
    keys.key(provider.signing_key.key_id)

    clock.advance(CACHE_LIFETIME - timedelta(seconds=1))
    keys.key(provider.signing_key.key_id)
    assert fetches(provider) == 1

    clock.advance(timedelta(seconds=1))
    keys.key(provider.signing_key.key_id)
    assert fetches(provider) == 2


def test_a_rotated_key_is_fetched_when_a_token_first_names_it(
    keys: SigningKeys, provider: IdentityProvider, clock: FixedClock
) -> None:
    keys.key(provider.signing_key.key_id)
    clock.advance(MIN_REFRESH_INTERVAL)

    rotated = provider.rotate()

    assert keys.key(rotated.key_id).key_id == rotated.key_id
    assert fetches(provider) == 2


def test_an_unknown_key_id_is_rejected_after_one_refresh(
    keys: SigningKeys, provider: IdentityProvider, clock: FixedClock
) -> None:
    keys.key(provider.signing_key.key_id)
    clock.advance(MIN_REFRESH_INTERVAL)

    with pytest.raises(UnknownSigningKey):
        keys.key("forged-key-id")

    assert fetches(provider) == 2


def test_unknown_key_ids_never_make_the_keys_be_fetched_more_than_once_per_interval(
    keys: SigningKeys, provider: IdentityProvider, clock: FixedClock
) -> None:
    keys.key(provider.signing_key.key_id)

    for attempt in range(50):
        with pytest.raises(UnknownSigningKey):
            keys.key(f"forged-key-id-{attempt}")
        clock.advance(timedelta(seconds=1))

    # 50 seconds: the first fetch, then at most one per interval.
    assert fetches(provider) == 1 + 50 // int(MIN_REFRESH_INTERVAL.total_seconds())


def test_a_cold_start_while_the_provider_is_down_is_unavailable(
    keys: SigningKeys, provider: IdentityProvider
) -> None:
    provider.available = False

    with pytest.raises(IdentityProviderUnavailable):
        keys.key(provider.signing_key.key_id)


def test_during_an_outage_the_cached_keys_stay_in_use_for_a_bounded_time(
    keys: SigningKeys, provider: IdentityProvider, clock: FixedClock
) -> None:
    key_id = provider.signing_key.key_id
    keys.key(key_id)
    provider.available = False

    clock.advance(CACHE_LIFETIME + MAX_STALENESS - timedelta(seconds=1))
    assert keys.key(key_id).key_id == key_id

    clock.advance(timedelta(seconds=1))
    with pytest.raises(IdentityProviderUnavailable):
        keys.key(key_id)


def test_during_an_outage_the_provider_is_asked_at_most_once_per_interval(
    keys: SigningKeys, provider: IdentityProvider, clock: FixedClock
) -> None:
    key_id = provider.signing_key.key_id
    keys.key(key_id)
    provider.available = False
    clock.advance(CACHE_LIFETIME)

    for _ in range(40):
        keys.key(key_id)
        clock.advance(timedelta(seconds=1))

    # 40 seconds of requests: the first fetch, then attempts at 5:00 and 5:30.
    assert fetches(provider) == 1 + 1 + 1


def test_an_unknown_key_id_during_an_outage_is_unavailable_not_invalid(
    keys: SigningKeys, provider: IdentityProvider, clock: FixedClock
) -> None:
    """The provider may have rotated to that key: without it, nobody can tell."""
    keys.key(provider.signing_key.key_id)
    provider.available = False
    clock.advance(MIN_REFRESH_INTERVAL)

    with pytest.raises(IdentityProviderUnavailable):
        keys.key("rotated-while-down")


def test_the_keys_recover_once_the_provider_is_back(
    keys: SigningKeys, provider: IdentityProvider, clock: FixedClock
) -> None:
    provider.available = False
    with pytest.raises(IdentityProviderUnavailable):
        keys.key(provider.signing_key.key_id)

    provider.available = True
    clock.advance(MIN_REFRESH_INTERVAL)

    assert keys.key(provider.signing_key.key_id).key_id == provider.signing_key.key_id


def test_a_discovery_document_for_another_issuer_is_not_trusted(
    keys: SigningKeys, provider: IdentityProvider
) -> None:
    provider.discovery_changes["issuer"] = "https://elsewhere.example/realms/portled"

    with pytest.raises(IdentityProviderUnavailable):
        keys.key(provider.signing_key.key_id)

    assert provider.requests == [discovery_url(provider)]


def test_an_https_provider_may_not_point_at_plain_http_keys(
    provider: IdentityProvider, clock: FixedClock
) -> None:
    secure = dataclasses.replace(
        provider,
        issuer="https://identity.example/realms/a",
        discovery_changes={"jwks_uri": "http://identity.example/realms/a/certs"},
    )

    with pytest.raises(IdentityProviderUnavailable):
        keys_of(secure, clock).key(secure.signing_key.key_id)


def test_only_signing_keys_with_an_id_and_an_allowed_algorithm_are_kept(
    provider: IdentityProvider, unpublished_key: SigningKey
) -> None:
    signing = provider.signing_key.public_jwk()
    jwks = {
        "keys": [
            signing,
            {**unpublished_key.public_jwk(), "use": "enc", "alg": "RSA-OAEP"},
            {**unpublished_key.public_jwk(), "kid": "rs384", "alg": "RS384"},
            {key: value for key, value in signing.items() if key != "kid"},
            {"kid": "unknown-type", "kty": "unknown"},
            "not a key",
        ]
    }

    assert list(signing_keys(jwks, ["RS256"])) == [provider.signing_key.key_id]


def test_a_key_without_an_algorithm_gets_the_one_its_type_implies(
    provider: IdentityProvider,
) -> None:
    jwk = {
        key: value
        for key, value in provider.signing_key.public_jwk().items()
        if key != "alg"
    }

    [key] = signing_keys({"keys": [jwk]}, ["RS256"]).values()

    assert key.algorithm_name == "RS256"


@pytest.mark.parametrize(
    "jwks", [{"keys": "none"}, ["a list"], None], ids=["keys", "list", "null"]
)
def test_a_document_that_is_not_a_jwks_is_refused(jwks: object) -> None:
    with pytest.raises(ProviderRequestFailed, match="invalid_jwks"):
        signing_keys(jwks, ["RS256"])


def test_a_jwks_left_without_usable_keys_retires_the_cached_ones(
    keys: SigningKeys, provider: IdentityProvider, clock: FixedClock
) -> None:
    """The provider answered, so its answer stands: the keys it dropped stop
    working, rather than being kept as if it were down."""
    key_id = provider.signing_key.key_id
    keys.key(key_id)
    provider.published.clear()
    clock.advance(CACHE_LIFETIME)

    with pytest.raises(UnknownSigningKey):
        keys.key(key_id)


def test_a_cold_start_on_an_empty_jwks_knows_no_key(
    keys: SigningKeys, provider: IdentityProvider
) -> None:
    provider.published.clear()

    with pytest.raises(UnknownSigningKey):
        keys.key(provider.signing_key.key_id)


@pytest.mark.parametrize(
    ("key_ops", "kept"),
    [
        (["verify"], True),
        (["sign", "verify"], True),
        (["encrypt"], False),
        (["wrapKey", "unwrapKey"], False),
        ("verify", False),
    ],
    ids=["verify", "sign-and-verify", "encrypt", "wrap", "not-a-list"],
)
def test_a_key_is_kept_only_if_its_operations_allow_verifying(
    provider: IdentityProvider, key_ops: object, kept: bool
) -> None:
    """RFC 7517 section 4.3: key_ops says what the key may be used for, even
    when use and alg are absent."""
    jwk = {
        name: value
        for name, value in provider.signing_key.public_jwk().items()
        if name not in {"use", "alg"}
    }

    found = signing_keys({"keys": [{**jwk, "key_ops": key_ops}]}, ["RS256"])

    assert bool(found) is kept


def test_a_failed_attempt_waits_from_when_it_ended(
    provider: IdentityProvider, clock: FixedClock
) -> None:
    """An attempt that took a long timeout must not let the requests queued
    behind it ask again at once: they use the cached keys."""
    keys = keys_of(provider, clock)
    key_id = provider.signing_key.key_id
    keys.key(key_id)
    provider.available = False
    provider.delay = (MIN_REFRESH_INTERVAL + timedelta(seconds=10)).total_seconds()
    clock.advance(CACHE_LIFETIME)

    first = keys.key(key_id)
    second = keys.key(key_id)

    assert first.key_id == second.key_id == key_id
    # The first fetch, then the one slow attempt: the second request waits.
    assert fetches(provider) == 2


@pytest.mark.parametrize(
    "jwks_uri",
    [
        "http://identity.example:not-a-port/certs",
        "http://[::1/certs",
        "ftp://identity.example/certs",
    ],
    ids=["port", "host", "scheme"],
)
def test_a_discovered_jwks_uri_that_is_not_a_url_to_fetch_is_not_trusted(
    keys: SigningKeys, provider: IdentityProvider, jwks_uri: str
) -> None:
    provider.discovery_changes["jwks_uri"] = jwks_uri

    with pytest.raises(IdentityProviderUnavailable):
        keys.key(provider.signing_key.key_id)


@pytest.mark.parametrize(
    "url",
    [
        "http://identity.example:not-a-port/doc",
        "http://[::1/doc",
        "http://identity provider.example/doc",
        "file:///etc/hosts",
    ],
    ids=["port", "host", "space-in-host", "scheme"],
)
def test_a_url_that_is_not_one_to_fetch_is_refused_before_any_request(url: str) -> None:
    with pytest.raises(ProviderRequestFailed, match="unsupported_url"):
        fetch_json(url, 1)


def test_a_malformed_key_never_costs_the_keys_beside_it(
    provider: IdentityProvider,
) -> None:
    good = provider.signing_key.public_jwk()
    jwks = {
        "keys": [
            {**good, "kid": "listed-alg", "alg": ["RS256"]},
            {**good, "kid": "listed-kty", "kty": ["RSA"]},
            {**good, "kid": "numeric-modulus", "n": 12345},
            # A symmetric key without its secret: PyJWK raises KeyError for it.
            {"kty": "oct", "kid": "octet-without-k"},
            # Of an algorithm that isn't allowed: left out before it is parsed.
            {"kty": "oct", "kid": "hs256-without-k", "alg": "HS256"},
            good,
        ]
    }

    assert list(signing_keys(jwks, ["RS256"])) == [provider.signing_key.key_id]

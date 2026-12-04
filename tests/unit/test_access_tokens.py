"""Validating an access token locally (docs/security.md#access-tokens).

The keys come from the stand-in provider's documents, handed over without a
network. tests/integration/auth/test_jwks_over_http.py fetches them over HTTP.
"""

import base64
import dataclasses
import hashlib
import hmac
import json
import time
from collections.abc import Collection, Mapping
from datetime import timedelta
from typing import TYPE_CHECKING

import jwt
import pytest
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from src.auth.access_tokens import AccessTokenValidator, InvalidAccessToken
from src.auth.identity import AuthenticatedIdentity
from src.auth.signing_keys import FetchJson, ProviderRequestFailed, SigningKeys
from src.common.clock import FixedClock

if TYPE_CHECKING:
    from conftest import IdentityProvider, SigningKey

AUDIENCE = "portled-api"
CACHE_LIFETIME = timedelta(minutes=5)


def documents_of(provider: IdentityProvider) -> FetchJson:
    """The provider's discovery document and JWKS, by URL, as a fetch would get
    them. Each URL asked for is recorded in ``provider.requests``."""

    def fetch(url: str, _timeout: float) -> object:
        provider.requests.append(url)
        documents = {
            f"{provider.issuer}/.well-known/openid-configuration": provider.discovery,
            provider.jwks_uri: provider.jwks,
        }
        if not provider.available or url not in documents:
            raise ProviderRequestFailed("unreachable")
        return documents[url]()

    return fetch


def validator_for(
    provider: IdentityProvider, clock: FixedClock, algorithms: Collection[str]
) -> AccessTokenValidator:
    keys = SigningKeys(
        discovery_url=f"{provider.issuer}/.well-known/openid-configuration",
        issuer=provider.issuer,
        algorithms=algorithms,
        cache_lifetime=CACHE_LIFETIME,
        timeout=5,
        clock=clock,
        fetch=documents_of(provider),
    )
    return AccessTokenValidator(
        keys, issuer=provider.issuer, audience=AUDIENCE, algorithms=algorithms
    )


@pytest.fixture
def provider(offline_identity_provider: IdentityProvider) -> IdentityProvider:
    return offline_identity_provider


@pytest.fixture
def validator(provider: IdentityProvider, clock: FixedClock) -> AccessTokenValidator:
    return validator_for(provider, clock, ["RS256"])


def rejection(validator: AccessTokenValidator, token: str) -> str:
    """Why ``validator`` rejects ``token``."""
    with pytest.raises(InvalidAccessToken) as rejected:
        validator.validate(token)
    return rejected.value.reason


def now() -> int:
    return int(time.time())


# Valid tokens


def test_a_valid_token_gives_its_issuer_subject_and_roles(
    validator: AccessTokenValidator, provider: IdentityProvider
) -> None:
    token = provider.access_token("alice-id", roles=["portled-user", "auditor"])

    identity = validator.validate(token)

    assert identity == AuthenticatedIdentity(
        issuer=provider.issuer,
        subject="alice-id",
        roles=frozenset({"portled-user", "auditor"}),
        client_id="portled-swagger",
    )


@pytest.mark.parametrize(
    ("changes", "omit", "client_id"),
    [
        ({"client_id": "portled-cli"}, [], "portled-cli"),
        ({"azp": "portled-cli"}, [], "portled-cli"),
        ({}, ["azp"], None),
    ],
    ids=["client-id-claim-wins", "azp", "neither"],
)
def test_the_client_comes_from_client_id_or_else_azp(
    validator: AccessTokenValidator,
    provider: IdentityProvider,
    changes: dict[str, object],
    omit: list[str],
    client_id: str | None,
) -> None:
    token = provider.access_token(claims=changes, omit=omit)

    assert validator.validate(token).client_id == client_id


def test_a_client_id_that_is_not_a_string_is_rejected(
    validator: AccessTokenValidator, provider: IdentityProvider
) -> None:
    token = provider.access_token(claims={"client_id": ["portled-cli"]})

    assert rejection(validator, token) == "invalid_client_id"


def test_a_token_without_roles_has_none(
    validator: AccessTokenValidator, provider: IdentityProvider
) -> None:
    token = provider.access_token(omit=["roles"])

    assert validator.validate(token).roles == frozenset()


def test_an_audience_list_that_names_the_api_is_accepted(
    validator: AccessTokenValidator, provider: IdentityProvider
) -> None:
    token = provider.access_token(claims={"aud": ["account", AUDIENCE]})

    assert validator.validate(token).issuer == provider.issuer


@pytest.mark.parametrize("token_type", ["at+jwt", "AT+JWT", "application/at+jwt"])
def test_both_rfc_9068_token_types_are_accepted(
    validator: AccessTokenValidator, provider: IdentityProvider, token_type: str
) -> None:
    token = provider.access_token("alice-id", headers={"typ": token_type})

    assert validator.validate(token).subject == "alice-id"


def test_a_token_just_past_its_expiry_passes_within_the_clock_skew(
    validator: AccessTokenValidator, provider: IdentityProvider
) -> None:
    token = provider.access_token(claims={"exp": now() - 10, "iat": now() - 310})

    assert validator.validate(token).issuer == provider.issuer


# Signatures, keys and algorithms


def test_a_token_signed_by_another_key_under_a_published_key_id_is_rejected(
    validator: AccessTokenValidator,
    provider: IdentityProvider,
    unpublished_key: SigningKey,
) -> None:
    impostor = dataclasses.replace(unpublished_key, key_id=provider.signing_key.key_id)

    assert rejection(validator, provider.access_token(key=impostor)) == "bad_signature"


def test_a_changed_payload_breaks_the_signature(
    validator: AccessTokenValidator, provider: IdentityProvider
) -> None:
    header, _, signature = provider.access_token("alice-id").split(".")
    claims = {**_claims(provider.access_token("boris-id")), "roles": ["admin"]}

    forged = ".".join([header, _encode(claims), signature])

    assert rejection(validator, forged) == "bad_signature"


def test_a_key_the_provider_does_not_publish_is_rejected(
    validator: AccessTokenValidator,
    provider: IdentityProvider,
    unpublished_key: SigningKey,
) -> None:
    token = provider.access_token(key=unpublished_key)

    assert rejection(validator, token) == "unknown_key"


def test_a_token_without_a_key_id_is_rejected(
    validator: AccessTokenValidator, provider: IdentityProvider
) -> None:
    token = jwt.encode(
        _claims(provider.access_token()),
        provider.signing_key.private_key,
        algorithm="RS256",
        headers={"typ": "at+jwt"},
    )

    assert rejection(validator, token) == "no_key_id"


def test_hmac_signed_with_the_public_key_is_rejected(
    validator: AccessTokenValidator, provider: IdentityProvider
) -> None:
    """The algorithm-confusion attack: HS256 with the published RSA key as the
    shared secret."""
    public_key = provider.signing_key.private_key.public_key().public_bytes(
        Encoding.PEM, PublicFormat.SubjectPublicKeyInfo
    )
    header = {"typ": "at+jwt", "alg": "HS256", "kid": provider.signing_key.key_id}
    signing_input = f"{_encode(header)}.{_encode(_claims(provider.access_token()))}"
    signature = hmac.digest(public_key, signing_input.encode(), hashlib.sha256)

    forged = f"{signing_input}.{_b64(signature)}"

    assert rejection(validator, forged) == "algorithm_not_allowed"


def test_an_unsigned_token_is_rejected(
    validator: AccessTokenValidator, provider: IdentityProvider
) -> None:
    header = {"typ": "at+jwt", "alg": "none", "kid": provider.signing_key.key_id}

    unsigned = f"{_encode(header)}.{_encode(_claims(provider.access_token()))}."

    assert rejection(validator, unsigned) == "algorithm_not_allowed"


def test_an_algorithm_that_is_not_allowed_is_rejected(
    validator: AccessTokenValidator, provider: IdentityProvider
) -> None:
    token = jwt.encode(
        _claims(provider.access_token()),
        provider.signing_key.private_key,
        algorithm="RS384",
        headers={"typ": "at+jwt", "kid": provider.signing_key.key_id},
    )

    assert rejection(validator, token) == "algorithm_not_allowed"


def test_an_allowed_algorithm_that_the_key_is_not_for_is_rejected(
    provider: IdentityProvider, clock: FixedClock
) -> None:
    """The key's own algorithm decides, not the token's header: an RS256 key
    never verifies an RS384 signature, even when both are allowed."""
    validator = validator_for(provider, clock, ["RS256", "RS384"])
    token = jwt.encode(
        _claims(provider.access_token()),
        provider.signing_key.private_key,
        algorithm="RS384",
        headers={"typ": "at+jwt", "kid": provider.signing_key.key_id},
    )

    assert rejection(validator, token) == "algorithm_not_allowed"


@pytest.mark.parametrize(
    "algorithm", [["RS256"], {"name": "RS256"}, 256, None], ids=str
)
def test_an_algorithm_that_is_not_a_string_is_rejected_not_a_crash(
    validator: AccessTokenValidator, provider: IdentityProvider, algorithm: object
) -> None:
    """An unhashable value must not reach the allow-list as a TypeError: the
    client gets 401, never 500."""
    header = {"typ": "at+jwt", "alg": algorithm, "kid": provider.signing_key.key_id}
    token = f"{_encode(header)}.{_encode(_claims(provider.access_token()))}.c2ln"

    with pytest.raises(InvalidAccessToken):
        validator.validate(token)


def test_an_unknown_critical_header_is_rejected(
    validator: AccessTokenValidator, provider: IdentityProvider
) -> None:
    """RFC 7515 section 4.1.11: a token whose header marks an extension the API
    doesn't know as critical is refused."""
    token = provider.access_token(headers={"crit": ["x-unknown"], "x-unknown": 1})

    # PyJWT refuses it while reading the header, before any key is chosen.
    assert rejection(validator, token) == "malformed"


# Claims


def test_an_expired_token_is_rejected(
    validator: AccessTokenValidator, provider: IdentityProvider
) -> None:
    token = provider.access_token(claims={"exp": now() - 60, "iat": now() - 360})

    assert rejection(validator, token) == "expired"


@pytest.mark.parametrize("claim", ["nbf", "iat"])
def test_a_token_that_is_not_valid_yet_is_rejected(
    validator: AccessTokenValidator, provider: IdentityProvider, claim: str
) -> None:
    token = provider.access_token(claims={claim: now() + 120})

    assert rejection(validator, token) == "not_yet_valid"


def test_another_issuer_is_rejected(
    validator: AccessTokenValidator, provider: IdentityProvider
) -> None:
    token = provider.access_token(
        claims={"iss": "https://elsewhere.example/realms/portled"}
    )

    assert rejection(validator, token) == "wrong_issuer"


@pytest.mark.parametrize(
    "audience",
    ["account", ["account", "portled-swagger"], "portled-api-staging"],
    ids=["another-api", "list-without-the-api", "lookalike"],
)
def test_a_token_for_another_audience_is_rejected(
    validator: AccessTokenValidator,
    provider: IdentityProvider,
    audience: str | list[str],
) -> None:
    token = provider.access_token(claims={"aud": audience})

    assert rejection(validator, token) == "wrong_audience"


@pytest.mark.parametrize("claim", ["iss", "sub", "aud", "exp", "iat"])
def test_a_token_without_a_required_claim_is_rejected(
    validator: AccessTokenValidator, provider: IdentityProvider, claim: str
) -> None:
    token = provider.access_token(omit=[claim])

    assert rejection(validator, token) == "missing_claim"


@pytest.mark.parametrize(
    "subject",
    ["", "x" * 256, "alice\x00", "alice\nboris"],
    ids=["empty", "too-long", "nul", "line-break"],
)
def test_a_subject_that_cannot_name_an_identity_is_rejected(
    validator: AccessTokenValidator, provider: IdentityProvider, subject: str
) -> None:
    token = provider.access_token(claims={"sub": subject})

    assert rejection(validator, token) == "invalid_subject"


def test_a_subject_that_is_not_a_string_is_rejected(
    validator: AccessTokenValidator, provider: IdentityProvider
) -> None:
    token = provider.access_token(claims={"sub": 42})

    assert rejection(validator, token) == "invalid"


@pytest.mark.parametrize(
    "roles",
    ["portled-user", [1, 2], {"portled-user": True}],
    ids=["string", "numbers", "object"],
)
def test_roles_that_are_not_a_list_of_names_are_rejected(
    validator: AccessTokenValidator, provider: IdentityProvider, roles: object
) -> None:
    token = provider.access_token(claims={"roles": roles})

    assert rejection(validator, token) == "invalid_roles"


# Token types


@pytest.mark.parametrize(
    "token_type",
    [None, "JWT", "ID", "Bearer", "dpop+jwt"],
    ids=["missing", "jwt", "id", "bearer", "other"],
)
def test_a_jwt_that_is_not_an_access_token_is_rejected(
    validator: AccessTokenValidator, provider: IdentityProvider, token_type: str | None
) -> None:
    token = provider.access_token(headers={"typ": token_type})

    assert rejection(validator, token) == "not_an_access_token"


def test_an_id_token_is_rejected(
    validator: AccessTokenValidator, provider: IdentityProvider
) -> None:
    """An ID token as the realm issues one: for the client, not the API."""
    id_token = provider.access_token(
        headers={"typ": "JWT"},
        claims={"aud": "portled-swagger", "typ": "ID", "nonce": "n-0S6_WzA2Mj"},
        omit=["scope", "roles"],
    )

    assert rejection(validator, id_token) == "not_an_access_token"


def test_an_id_token_relabelled_as_an_access_token_fails_on_its_audience(
    validator: AccessTokenValidator, provider: IdentityProvider
) -> None:
    id_token = provider.access_token(claims={"aud": "portled-swagger", "typ": "ID"})

    assert rejection(validator, id_token) == "wrong_audience"


@pytest.mark.parametrize(
    "token, reason",
    [
        ("", "malformed"),
        ("not-a-jwt", "malformed"),
        ("a.b.c", "malformed"),
        # Three segments whose header is {}, so it has no type.
        ("e30.e30.e30", "not_an_access_token"),
    ],
)
def test_a_malformed_token_is_rejected(
    validator: AccessTokenValidator, token: str, reason: str
) -> None:
    assert rejection(validator, token) == reason


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _encode(document: Mapping[str, object]) -> str:
    return _b64(json.dumps(document).encode())


def _claims(token: str) -> dict[str, object]:
    return jwt.decode(token, options={"verify_signature": False})

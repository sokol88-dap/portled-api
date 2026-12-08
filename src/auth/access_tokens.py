"""Validate access tokens locally with the provider's public keys (RFC 9068)."""

from collections.abc import Collection
from datetime import timedelta
from typing import cast

import jwt

from src.auth.identity import AuthenticatedIdentity, is_valid_subject
from src.auth.signing_keys import SigningKeys, UnknownSigningKey

# RFC 9068 section 4: anything else, such as an ID token's typ JWT, is refused.
ACCESS_TOKEN_TYPES = frozenset({"at+jwt", "application/at+jwt"})
REQUIRED_CLAIMS = ["iss", "sub", "aud", "exp", "iat"]
CLOCK_SKEW = timedelta(seconds=30)

# Subclasses come before the classes they extend.
_REJECTIONS: list[tuple[type[jwt.PyJWTError], str]] = [
    (jwt.ExpiredSignatureError, "expired"),
    (jwt.ImmatureSignatureError, "not_yet_valid"),
    (jwt.InvalidAudienceError, "wrong_audience"),
    (jwt.InvalidIssuerError, "wrong_issuer"),
    (jwt.MissingRequiredClaimError, "missing_claim"),
    (jwt.InvalidSignatureError, "bad_signature"),
    (jwt.InvalidAlgorithmError, "algorithm_not_allowed"),
]


class InvalidAccessToken(Exception):
    """``reason`` is only logged; the client learns just that the token is invalid."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class AccessTokenValidator:
    def __init__(
        self,
        keys: SigningKeys,
        *,
        issuer: str,
        audience: str,
        algorithms: Collection[str],
    ) -> None:
        self._keys = keys
        self._issuer = issuer
        self._audience = audience
        self._algorithms = frozenset(algorithms)

    def validate(self, token: str) -> AuthenticatedIdentity:
        # Unverified: the header only picks the trusted key and allowed algorithm.
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise InvalidAccessToken("malformed") from None
        token_type = header.get("typ")
        if not isinstance(token_type, str) or token_type.lower() not in (
            ACCESS_TOKEN_TYPES
        ):
            raise InvalidAccessToken("not_an_access_token")
        algorithm = header.get("alg")
        if not isinstance(algorithm, str) or algorithm not in self._algorithms:
            raise InvalidAccessToken("algorithm_not_allowed")
        key_id = header.get("kid")
        if not isinstance(key_id, str):
            raise InvalidAccessToken("no_key_id")
        try:
            key = self._keys.key(key_id)
        except UnknownSigningKey:
            raise InvalidAccessToken("unknown_key") from None
        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=[algorithm],
                audience=self._audience,
                issuer=self._issuer,
                leeway=CLOCK_SKEW,
                options={"require": REQUIRED_CLAIMS},
            )
        except jwt.PyJWTError as error:
            raise InvalidAccessToken(_rejection(error)) from None
        return AuthenticatedIdentity(
            issuer=self._issuer,
            subject=_subject(claims),
            roles=_roles(claims),
            client_id=_client_id(claims),
        )


def _rejection(error: jwt.PyJWTError) -> str:
    for kind, reason in _REJECTIONS:
        if isinstance(error, kind):
            return reason
    return "invalid"


def _subject(claims: dict[str, object]) -> str:
    """PyJWT has already checked that ``sub`` is a string."""
    subject = cast(str, claims["sub"])
    if not is_valid_subject(subject):
        raise InvalidAccessToken("invalid_subject")
    return subject


def _client_id(claims: dict[str, object]) -> str | None:
    """``client_id`` (RFC 9068), or else ``azp``, which Keycloak sets."""
    for claim in ("client_id", "azp"):
        value = claims.get(claim)
        if value is not None:
            if not isinstance(value, str):
                raise InvalidAccessToken("invalid_client_id")
            return value
    return None


def _roles(claims: dict[str, object]) -> frozenset[str]:
    roles = claims.get("roles", [])
    if not isinstance(roles, list) or not all(
        isinstance(role, str) for role in cast(list[object], roles)
    ):
        raise InvalidAccessToken("invalid_roles")
    return frozenset(cast(list[str], roles))

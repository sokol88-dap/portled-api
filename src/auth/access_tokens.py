"""Validating an OAuth 2.0 access token locally (docs/security.md#access-tokens).

The token is a JWT signed by the identity provider (RFC 9068). It is checked
here, with the provider's public keys, without asking the provider: the
signature, the algorithm, the token type, the issuer, the audience, the times
and the claims Portled needs.
"""

from collections.abc import Collection
from datetime import timedelta
from typing import cast

import jwt

from src.auth.identity import AuthenticatedIdentity, is_valid_subject
from src.auth.signing_keys import SigningKeys, UnknownSigningKey

# RFC 9068 section 4: a resource server rejects a JWT access token whose typ is
# anything else. An ID token, for one, is typ JWT.
ACCESS_TOKEN_TYPES = frozenset({"at+jwt", "application/at+jwt"})
# RFC 9068 section 2.2 requires these of every JWT access token.
REQUIRED_CLAIMS = ["iss", "sub", "aud", "exp", "iat"]
# How far the provider's clock may be from this one.
CLOCK_SKEW = timedelta(seconds=30)

# The reason logged for each way PyJWT rejects a token. Subclasses come before
# the classes they extend.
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
    """The token is not a valid access token for this API.

    ``reason`` is for the log only. The client learns no more than that the
    token is invalid.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class AccessTokenValidator:
    """Turns an access token into the identity it vouches for."""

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
        """The identity ``token`` vouches for.

        Raise ``InvalidAccessToken`` for a token that isn't valid, and
        ``IdentityProviderUnavailable`` when no trusted key can decide.
        """
        # The header is not verified yet. It only picks which trusted key and
        # which allowed algorithm to verify the token with.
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
        # A list or an object can't be looked up in the allow-list at all, and
        # PyJWT reads the header without checking its types.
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
    """The ``sub`` claim, which names the identity for good. PyJWT has checked
    that it is a string."""
    subject = cast(str, claims["sub"])
    if not is_valid_subject(subject):
        raise InvalidAccessToken("invalid_subject")
    return subject


def _client_id(claims: dict[str, object]) -> str | None:
    """The client the token was issued to: ``client_id`` (RFC 9068 section 2.2),
    or else ``azp`` (OpenID Connect Core section 2), which Keycloak sets."""
    for claim in ("client_id", "azp"):
        value = claims.get(claim)
        if value is not None:
            if not isinstance(value, str):
                raise InvalidAccessToken("invalid_client_id")
            return value
    return None


def _roles(claims: dict[str, object]) -> frozenset[str]:
    """The ``roles`` claim of RFC 9068 section 7.2.1.1, a list of role names."""
    roles = claims.get("roles", [])
    if not isinstance(roles, list) or not all(
        isinstance(role, str) for role in cast(list[object], roles)
    ):
        raise InvalidAccessToken("invalid_roles")
    return frozenset(cast(list[str], roles))

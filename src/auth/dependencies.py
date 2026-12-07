"""The identity of a request: its Bearer access token, validated locally, and the
local user it maps to (docs/security.md#identity-and-access)."""

import logging
from collections.abc import Awaitable, Callable, Collection
from http import HTTPStatus

from fastapi import Request
from fastapi.concurrency import run_in_threadpool

from src.api.errors import ApiError
from src.auth.access_tokens import AccessTokenValidator, InvalidAccessToken
from src.auth.identity import AuthenticatedIdentity, CurrentUser
from src.auth.service import AccountDisabled, user_for
from src.auth.signing_keys import MIN_REFRESH_INTERVAL, IdentityProviderUnavailable
from src.common.errors import (
    ACCESS_DENIED,
    ACCOUNT_DISABLED,
    IDENTITY_PROVIDER_UNAVAILABLE,
    INVALID_TOKEN,
    NOT_AUTHENTICATED,
)
from src.db.uow import UnitOfWork

logger = logging.getLogger(__name__)

# A 401 names the scheme that could succeed (RFC 6750 section 3).
BEARER_CHALLENGE = {"WWW-Authenticate": "Bearer"}
INVALID_TOKEN_CHALLENGE = {"WWW-Authenticate": 'Bearer error="invalid_token"'}
# RFC 6750 section 3.1: the token is valid, but grants too little.
INSUFFICIENT_SCOPE_CHALLENGE = {"WWW-Authenticate": 'Bearer error="insufficient_scope"'}
# The signing keys are asked for again no sooner than this.
_RETRY_AFTER = {"Retry-After": str(int(MIN_REFRESH_INTERVAL.total_seconds()))}

# The dependency that every route with a caller declares.
type CurrentUserDependency = Callable[[Request], Awaitable[CurrentUser]]


def current_user_dependency(
    validator: AccessTokenValidator,
    uow: UnitOfWork,
    required_role: str,
    user_clients: Collection[str],
) -> CurrentUserDependency:
    """A dependency that returns the request's ``CurrentUser``, or refuses it.

    Each check comes after the one before it passed:
    - ``401``: no Bearer token, or one that isn't a valid access token for this API
    - ``503``: no trusted signing key can decide
    - ``403``: the token wasn't issued to one of ``user_clients``, so it doesn't
      act for a person; or the identity lacks ``required_role``; or its local
      user is disabled

    No user is provisioned before the first two ``403`` checks pass, so a
    service's identity never becomes a user (docs/security.md#local-users).
    """

    async def current_user(request: Request) -> CurrentUser:
        # Validating a token can wait for the provider's keys over the network,
        # so it runs in the thread pool, off the event loop.
        identity = await run_in_threadpool(authenticated_identity, request, validator)
        if identity.client_id not in user_clients:
            raise access_denied("not_a_user_client")
        if required_role not in identity.roles:
            raise access_denied("missing_role")
        try:
            owner_id = await user_for(uow, identity)
        except AccountDisabled:
            logger.info("auth.access_denied", extra={"reason": ACCOUNT_DISABLED})
            raise ApiError(
                HTTPStatus.FORBIDDEN, ACCOUNT_DISABLED, "The account is disabled."
            ) from None
        return CurrentUser(owner_id, identity)

    return current_user


def access_denied(reason: str) -> ApiError:
    """403 ``access_denied`` for a valid token that may not use Portled. The
    client learns no more; ``reason`` goes to the log."""
    logger.info("auth.access_denied", extra={"reason": reason})
    return ApiError(
        HTTPStatus.FORBIDDEN,
        ACCESS_DENIED,
        "This identity may not use Portled.",
        headers=INSUFFICIENT_SCOPE_CHALLENGE,
    )


def authenticated_identity(
    request: Request, validator: AccessTokenValidator
) -> AuthenticatedIdentity:
    """The identity of ``Authorization: Bearer <access token>``.

    The header is read from the request, not declared as a parameter: OpenAPI
    describes it through the security schemes.
    """
    authorization = request.headers.get("authorization")
    if authorization is None:
        raise ApiError(
            HTTPStatus.UNAUTHORIZED,
            NOT_AUTHENTICATED,
            "Send an access token in the Authorization header.",
            headers=BEARER_CHALLENGE,
        )
    scheme, _, token = authorization.partition(" ")
    try:
        if scheme.lower() != "bearer":
            raise InvalidAccessToken("not_bearer")
        return validator.validate(token.strip())
    except InvalidAccessToken as rejection:
        logger.info("auth.token_rejected", extra={"reason": rejection.reason})
        raise ApiError(
            HTTPStatus.UNAUTHORIZED,
            INVALID_TOKEN,
            "The access token is invalid or expired.",
            headers=INVALID_TOKEN_CHALLENGE,
        ) from None
    except IdentityProviderUnavailable:
        raise ApiError(
            HTTPStatus.SERVICE_UNAVAILABLE,
            IDENTITY_PROVIDER_UNAVAILABLE,
            "The access token can't be checked now. Try again later.",
            headers=_RETRY_AFTER,
        ) from None

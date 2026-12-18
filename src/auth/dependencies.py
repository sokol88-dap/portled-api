"""The request's caller: its Bearer access token, and the local user it maps to or
the service it signs in as."""

import logging
from collections.abc import Awaitable, Callable, Collection
from http import HTTPStatus

from fastapi import Request
from fastapi.concurrency import run_in_threadpool

from src.api.errors import ApiError
from src.auth.access_tokens import AccessTokenValidator, InvalidAccessToken
from src.auth.identity import AuthenticatedIdentity, CurrentUser, ServiceCaller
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

BEARER_CHALLENGE = {"WWW-Authenticate": "Bearer"}
INVALID_TOKEN_CHALLENGE = {"WWW-Authenticate": 'Bearer error="invalid_token"'}
INSUFFICIENT_SCOPE_CHALLENGE = {"WWW-Authenticate": 'Bearer error="insufficient_scope"'}
_RETRY_AFTER = {"Retry-After": str(int(MIN_REFRESH_INTERVAL.total_seconds()))}

type CurrentUserDependency = Callable[[Request], Awaitable[CurrentUser]]
type ServiceCallerDependency = Callable[[Request], Awaitable[ServiceCaller]]


def current_user_dependency(
    validator: AccessTokenValidator,
    uow: UnitOfWork,
    required_role: str,
    user_clients: Collection[str],
) -> CurrentUserDependency:
    """Refuse with 401, 503 or 403, in that order, or return the ``CurrentUser``.

    A user is provisioned only after the client and role checks, so a service's
    identity never becomes one.
    """

    async def current_user(request: Request) -> CurrentUser:
        # Validation may fetch the provider's keys over the network.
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


def service_caller_dependency(
    validator: AccessTokenValidator,
    client_ids: Collection[str],
    required_role: str,
) -> ServiceCallerDependency:
    """Refuse with 401, 503 or 403, in that order, or return the ``ServiceCaller``.

    The same token checks as for a person, then the service's own client and role.
    It never finds or provisions a user (ADR-0022).
    """

    async def service_caller(request: Request) -> ServiceCaller:
        # Validation may fetch the provider's keys over the network.
        identity = await run_in_threadpool(authenticated_identity, request, validator)
        if identity.client_id is None or identity.client_id not in client_ids:
            raise access_denied("not_a_service_client")
        if required_role not in identity.roles:
            raise access_denied("missing_role")
        return ServiceCaller(identity.client_id)

    return service_caller


def access_denied(reason: str) -> ApiError:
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
    """Read the header directly: OpenAPI describes it by the security schemes."""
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

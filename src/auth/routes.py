"""``/api/v1/auth``: sign-in, the current user, sign-out and personal API tokens
(docs/api.md#sign-in-tokens-and-pages)."""

import asyncio
from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from src.api.errors import ApiError, FieldError, invalid_fields
from src.api.json_body import json_body, json_request_body
from src.api.openapi import (
    NO_CREDENTIALS,
    SESSION_ONLY_READ,
    SESSION_ONLY_WRITE,
    SESSION_OR_TOKEN_READ,
    error_responses,
)
from src.api.small_body import SmallBodyRoute
from src.auth import csrf
from src.auth.cookies import Cookies
from src.auth.dependencies import identity_dependencies, login_csrf_check
from src.auth.identity import Identity, SessionIdentity
from src.auth.schemas import IssuedTokenResponse, Me, TokenListItem, TokenRequest
from src.auth.sessions import (
    BrowserSessions,
    InvalidCredentials,
    RateLimited,
    SignInAttempt,
)
from src.auth.tokens import ExpiryOutOfRange, PersonalTokens, UnknownToken

UNAUTHORIZED = HTTPStatus.UNAUTHORIZED
FORBIDDEN = HTTPStatus.FORBIDDEN
# The /auth routes read at most a small body (api/small_body.py).
TOO_LARGE = HTTPStatus.CONTENT_TOO_LARGE
# Each sign-in checks a password with Argon2id, which takes 64 MiB, so one API
# process runs only this many at once (docs/security.md#passwords).
MAX_CONCURRENT_SIGN_INS = 4
# Responses that name the signed-in user, list their tokens or hold a secret.
_NOT_CACHED = {"Cache-Control": "no-store"}


def auth_router(
    sessions: BrowserSessions, tokens: PersonalTokens, cookies: Cookies, key: bytes
) -> APIRouter:
    """The routes, which keep sessions in ``sessions`` and tokens in ``tokens``,
    set ``cookies`` and derive CSRF tokens with ``key``."""
    identity = identity_dependencies(sessions, tokens, cookies, key)
    router = APIRouter(prefix="/api/v1/auth", tags=["auth"], route_class=SmallBodyRoute)
    # A sign-in waits for a slot in the event loop, not on a worker thread, so
    # waiting sign-ins never take the threads other requests need.
    sign_in_slots = asyncio.Semaphore(MAX_CONCURRENT_SIGN_INS)
    # Read only after the caller is known, so credentials are judged first.
    token_request = json_body(TokenRequest, identity.session_only)

    @router.post(
        "/login",
        status_code=HTTPStatus.SEE_OTHER,
        response_class=RedirectResponse,
        dependencies=[Depends(login_csrf_check(cookies, key))],
        openapi_extra=NO_CREDENTIALS,
        responses=error_responses(
            UNAUTHORIZED, FORBIDDEN, TOO_LARGE, HTTPStatus.TOO_MANY_REQUESTS
        ),
    )
    async def sign_in(
        request: Request,
        login: Annotated[str, Form()],
        password: Annotated[str, Form()],
        carried_secret: Annotated[
            str | None, Cookie(alias=cookies.session_name)
        ] = None,
    ) -> RedirectResponse:
        """Start a session and go back to the sign-in page, which now shows it."""
        attempt = SignInAttempt(
            login, password, client_address(request), carried_secret
        )
        try:
            async with sign_in_slots:
                secret = await run_in_threadpool(sessions.sign_in, attempt)
        except InvalidCredentials:
            raise ApiError(
                HTTPStatus.UNAUTHORIZED,
                "invalid_credentials",
                "The login or the password is wrong.",
            ) from None
        except RateLimited as limited:
            raise ApiError(
                HTTPStatus.TOO_MANY_REQUESTS,
                "rate_limited",
                "Too many failed sign-ins. Try again later.",
                headers={"Retry-After": str(limited.retry_after)},
            ) from None
        response = RedirectResponse("/login", status_code=HTTPStatus.SEE_OTHER)
        cookies.set_session(response, secret)
        return response

    @router.get(
        "/me",
        response_model_exclude_none=True,
        openapi_extra=SESSION_OR_TOKEN_READ,
        responses=error_responses(UNAUTHORIZED),
    )
    def me(
        caller: Annotated[Identity, Depends(identity.session_or_token)],
        response: Response,
    ) -> Me:
        """The signed-in user, and a session caller's CSRF token."""
        # Who is signed in depends on the credentials, so no cache may keep it.
        response.headers.update(_NOT_CACHED)
        if isinstance(caller, SessionIdentity):
            token = csrf.session_token(key, caller.session_id)
            return Me(id=caller.owner_id, login=caller.login, csrf_token=token)
        return Me(id=caller.owner_id, login=caller.login)

    @router.post(
        "/logout",
        status_code=HTTPStatus.NO_CONTENT,
        response_class=Response,
        openapi_extra=SESSION_ONLY_WRITE,
        responses=error_responses(UNAUTHORIZED, FORBIDDEN, TOO_LARGE),
    )
    def sign_out(
        caller: Annotated[SessionIdentity, Depends(identity.session_only)],
    ) -> Response:
        """End the session on the server and expire the browser's cookie."""
        sessions.sign_out(caller)
        response = Response(status_code=HTTPStatus.NO_CONTENT)
        cookies.expire_session(response)
        return response

    @router.get(
        "/tokens",
        openapi_extra=SESSION_ONLY_READ,
        responses=error_responses(UNAUTHORIZED, FORBIDDEN),
    )
    def list_tokens(
        caller: Annotated[SessionIdentity, Depends(identity.session_only)],
        response: Response,
    ) -> list[TokenListItem]:
        """The owner's tokens, oldest first. A secret is never listed."""
        # Whose tokens these are depends on the cookie, so no cache may keep them.
        response.headers.update(_NOT_CACHED)
        return [
            TokenListItem.model_validate(token, from_attributes=True)
            for token in tokens.list_tokens(caller.owner_id)
        ]

    @router.post(
        "/tokens",
        status_code=HTTPStatus.CREATED,
        openapi_extra={**SESSION_ONLY_WRITE, **json_request_body(TokenRequest)},
        responses=error_responses(UNAUTHORIZED, FORBIDDEN, TOO_LARGE),
    )
    def issue_token(
        caller: Annotated[SessionIdentity, Depends(identity.session_only)],
        body: Annotated[TokenRequest, Depends(token_request)],
        response: Response,
    ) -> IssuedTokenResponse:
        """Issue a token. This is the only response that holds its secret."""
        try:
            issued = tokens.issue(caller.owner_id, body.name, body.expires_at)
        except ExpiryOutOfRange:
            raise invalid_fields(
                [FieldError(path="expires_at", reason="expires_at_out_of_range")]
            ) from None
        response.headers.update(_NOT_CACHED)
        return IssuedTokenResponse(
            id=issued.id,
            name=issued.name,
            expires_at=issued.expires_at,
            token=issued.secret,
        )

    @router.delete(
        "/tokens/{token_id}",
        status_code=HTTPStatus.NO_CONTENT,
        response_class=Response,
        openapi_extra=SESSION_ONLY_WRITE,
        responses=error_responses(UNAUTHORIZED, FORBIDDEN, HTTPStatus.NOT_FOUND),
    )
    def revoke_token(
        caller: Annotated[SessionIdentity, Depends(identity.session_only)],
        token_id: UUID,
    ) -> Response:
        """Revoke a token. Another owner's token is not found."""
        try:
            tokens.revoke(caller.owner_id, token_id)
        except UnknownToken:
            raise ApiError(
                HTTPStatus.NOT_FOUND, "not_found", "The token does not exist."
            ) from None
        return Response(status_code=HTTPStatus.NO_CONTENT)

    return router


def client_address(request: Request) -> str:
    """The address the per-address sign-in limit counts: the socket's peer, or the
    client that a trusted proxy names."""
    return "" if request.client is None else request.client.host

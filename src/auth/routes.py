"""``/api/v1/auth``: sign-in, the current user and sign-out
(docs/api.md#sign-in-tokens-and-pages)."""

import asyncio
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Cookie, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from src.api.errors import ApiError
from src.api.small_body import SmallBodyRoute
from src.auth.cookies import Cookies
from src.auth.dependencies import login_csrf_check, signed_in_dependency
from src.auth.schemas import Me
from src.auth.sessions import (
    BrowserSessions,
    Identity,
    InvalidCredentials,
    RateLimited,
    SignInAttempt,
)

# Each sign-in checks a password with Argon2id, which takes 64 MiB, so one API
# process runs only this many at once (docs/security.md#passwords).
MAX_CONCURRENT_SIGN_INS = 4


def auth_router(sessions: BrowserSessions, cookies: Cookies, key: bytes) -> APIRouter:
    """The routes, which keep sessions in ``sessions``, set ``cookies`` and derive
    CSRF tokens with ``key``."""
    signed_in = signed_in_dependency(sessions, cookies, key)
    router = APIRouter(prefix="/api/v1/auth", tags=["auth"], route_class=SmallBodyRoute)
    # A sign-in waits for a slot in the event loop, not on a worker thread, so
    # waiting sign-ins never take the threads other requests need.
    sign_in_slots = asyncio.Semaphore(MAX_CONCURRENT_SIGN_INS)

    @router.post(
        "/login",
        status_code=HTTPStatus.SEE_OTHER,
        response_class=RedirectResponse,
        dependencies=[Depends(login_csrf_check(cookies, key))],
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

    @router.get("/me")
    def me(identity: Annotated[Identity, Depends(signed_in)], response: Response) -> Me:
        # Who is signed in depends on the cookie, so no cache may keep it.
        response.headers["Cache-Control"] = "no-store"
        return Me(id=identity.owner_id, login=identity.login)

    @router.post("/logout", status_code=HTTPStatus.NO_CONTENT, response_class=Response)
    def sign_out(identity: Annotated[Identity, Depends(signed_in)]) -> Response:
        """End the session on the server and expire the browser's cookie."""
        sessions.sign_out(identity)
        response = Response(status_code=HTTPStatus.NO_CONTENT)
        cookies.expire_session(response)
        return response

    return router


def client_address(request: Request) -> str:
    """The address the per-address sign-in limit counts: the socket's peer, or the
    client that a trusted proxy names."""
    return "" if request.client is None else request.client.host

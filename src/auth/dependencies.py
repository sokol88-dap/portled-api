"""Request checks for sign-in and for the browser session: the CSRF tokens and the
session cookie (docs/security.md#identity-resolution, docs/security.md#csrf)."""

from collections.abc import Awaitable, Callable
from http import HTTPStatus
from typing import Annotated

from fastapi import Cookie, Depends, Form, Header, Request

from src.api.errors import ApiError
from src.auth import csrf
from src.auth.cookies import Cookies
from src.auth.sessions import BrowserSessions, Identity

UNSAFE_METHODS = frozenset({"POST", "PATCH", "PUT", "DELETE"})


def csrf_invalid() -> ApiError:
    return ApiError(
        HTTPStatus.FORBIDDEN, "csrf_invalid", "The CSRF token is missing or wrong."
    )


def login_csrf_check(cookies: Cookies, key: bytes) -> Callable[..., Awaitable[None]]:
    """The check of the sign-in form's ``_csrf`` against the pre-session cookie.

    It runs as a dependency, so it answers before any form field is validated and
    before the credentials are checked.
    """

    async def check_login_csrf(
        token: Annotated[str | None, Form(alias="_csrf")] = None,
        presession: Annotated[str | None, Cookie(alias=cookies.presession_name)] = None,
    ) -> None:
        if presession is None or not csrf.matches(
            csrf.login_token(key, presession), token
        ):
            raise csrf_invalid()

    return check_login_csrf


FORM_MEDIA_TYPE = "application/x-www-form-urlencoded"


async def submitted_session_token(
    request: Request,
    header: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
) -> str | None:
    """The session's CSRF token, from ``X-CSRF-Token`` or a URL-encoded form's
    ``_csrf``. A safe method needs none, so its body is never read, and no other
    kind of body is parsed for it."""
    if header is not None or request.method not in UNSAFE_METHODS:
        return header
    media_type = request.headers.get("content-type", "").partition(";")[0]
    if media_type.strip().lower() != FORM_MEDIA_TYPE:
        return None
    token = (await request.form()).get("_csrf")
    return token if isinstance(token, str) else None


def signed_in_dependency(
    sessions: BrowserSessions, cookies: Cookies, key: bytes
) -> Callable[..., Identity]:
    """The identity of a request signed in by session cookie. An unsafe method also
    needs the session's CSRF token."""

    def signed_in(
        request: Request,
        submitted_token: Annotated[str | None, Depends(submitted_session_token)],
        secret: Annotated[str | None, Cookie(alias=cookies.session_name)] = None,
    ) -> Identity:
        if secret is None:
            raise ApiError(
                HTTPStatus.UNAUTHORIZED, "not_authenticated", "Sign in first."
            )
        identity = sessions.resolve(secret)
        if identity is None:
            raise ApiError(
                HTTPStatus.UNAUTHORIZED,
                "invalid_session",
                "The session has ended. Sign in again.",
            )
        expected = csrf.session_token(key, identity.session_id)
        if request.method in UNSAFE_METHODS and not csrf.matches(
            expected, submitted_token
        ):
            raise csrf_invalid()
        return identity

    return signed_in

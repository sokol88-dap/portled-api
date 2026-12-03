"""Request checks for sign-in and for identity: the CSRF tokens, the session
cookie and the Bearer token (docs/security.md#identity-resolution,
docs/security.md#csrf)."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from typing import Annotated

from fastapi import Cookie, Depends, Form, Header, Request

from src.api.errors import ApiError
from src.auth import csrf
from src.auth.cookies import Cookies
from src.auth.identity import Identity, SessionIdentity, TokenIdentity
from src.auth.sessions import BrowserSessions
from src.auth.tokens import PersonalTokens

UNSAFE_METHODS = frozenset({"POST", "PATCH", "PUT", "DELETE"})
# A 401 names the scheme that could succeed (RFC 7235 section 3.1). A Bearer
# token is one, wherever the endpoint takes it (RFC 6750 section 3).
BEARER_CHALLENGE = {"WWW-Authenticate": "Bearer"}
INVALID_TOKEN_CHALLENGE = {"WWW-Authenticate": 'Bearer error="invalid_token"'}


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


@dataclass(frozen=True, slots=True)
class IdentityDependencies:
    """The identity of a request, for an endpoint that takes a session or a
    Bearer token, and for a session-only endpoint."""

    session_or_token: Callable[..., Identity]
    session_only: Callable[..., SessionIdentity]


def identity_dependencies(
    sessions: BrowserSessions, tokens: PersonalTokens, cookies: Cookies, key: bytes
) -> IdentityDependencies:
    """Both follow the order in docs/security.md#identity-resolution. A request
    that has an ``Authorization`` header is judged by it alone, even if it also
    carries a valid session cookie."""

    def session_identity(
        request: Request,
        secret: str | None,
        submitted_token: str | None,
        challenge: Mapping[str, str] | None,
    ) -> SessionIdentity:
        """The identity of the session cookie. An unsafe method also needs the
        session's CSRF token. A 401 carries ``challenge`` as its headers."""
        if secret is None:
            raise ApiError(
                HTTPStatus.UNAUTHORIZED,
                "not_authenticated",
                "Sign in first.",
                headers=challenge,
            )
        identity = sessions.resolve(secret)
        if identity is None:
            raise ApiError(
                HTTPStatus.UNAUTHORIZED,
                "invalid_session",
                "The session has ended. Sign in again.",
                headers=challenge,
            )
        expected = csrf.session_token(key, identity.session_id)
        if request.method in UNSAFE_METHODS and not csrf.matches(
            expected, submitted_token
        ):
            raise csrf_invalid()
        return identity

    def token_identity(authorization: str) -> TokenIdentity:
        """The identity of ``Authorization: Bearer <token>``. Any other header,
        and an unknown, expired or revoked token, gets 401."""
        scheme, _, credentials = authorization.partition(" ")
        identity = None
        if scheme.lower() == "bearer":
            identity = tokens.resolve(credentials.strip())
        if identity is None:
            raise ApiError(
                HTTPStatus.UNAUTHORIZED,
                "invalid_token",
                "The token is unknown, expired or revoked.",
                headers=INVALID_TOKEN_CHALLENGE,
            )
        return identity

    def session_or_token(
        request: Request,
        submitted_token: Annotated[str | None, Depends(submitted_session_token)],
        secret: Annotated[str | None, Cookie(alias=cookies.session_name)] = None,
    ) -> Identity:
        # Read from the request, not declared as a parameter: OpenAPI describes
        # the header through the bearerToken scheme.
        authorization = request.headers.get("authorization")
        if authorization is not None:
            return token_identity(authorization)
        return session_identity(request, secret, submitted_token, BEARER_CHALLENGE)

    def session_only(
        request: Request,
        submitted_token: Annotated[str | None, Depends(submitted_session_token)],
        secret: Annotated[str | None, Cookie(alias=cookies.session_name)] = None,
    ) -> SessionIdentity:
        authorization = request.headers.get("authorization")
        if authorization is not None:
            token_identity(authorization)
            raise ApiError(
                HTTPStatus.FORBIDDEN,
                "session_required",
                "This endpoint takes only a browser session, not a token.",
            )
        # No HTTP scheme opens a session-only endpoint, so no challenge applies.
        return session_identity(request, secret, submitted_token, None)

    return IdentityDependencies(session_or_token, session_only)

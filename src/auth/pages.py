"""``GET /login``: the sign-in form, or the signed-in view, and its script
(docs/api.md#sign-in-tokens-and-pages)."""

import html
import secrets
from importlib.resources import files
from string import Template
from typing import Annotated

from fastapi import APIRouter, Cookie
from fastapi.responses import HTMLResponse, Response

from src.auth import csrf
from src.auth.cookies import Cookies
from src.auth.identity import SessionIdentity
from src.auth.sessions import BrowserSessions

_PACKAGE = files("src.auth")
SIGN_IN_PAGE = Template((_PACKAGE / "templates" / "login.html").read_text("utf-8"))
SIGNED_IN_PAGE = Template(
    (_PACKAGE / "templates" / "signed_in.html").read_text("utf-8")
)
LOGIN_SCRIPT = (_PACKAGE / "static" / "login.js").read_text("utf-8")
# The page holds CSRF tokens, which no cache should keep.
_NOT_CACHED = {"Cache-Control": "no-store"}


def login_page_router(
    sessions: BrowserSessions, cookies: Cookies, key: bytes
) -> APIRouter:
    router = APIRouter()

    @router.get("/login", response_class=HTMLResponse)
    def login_page(
        secret: Annotated[str | None, Cookie(alias=cookies.session_name)] = None,
        presession: Annotated[str | None, Cookie(alias=cookies.presession_name)] = None,
    ) -> HTMLResponse:
        identity = None if secret is None else sessions.resolve(secret)
        if identity is None:
            return sign_in_page(cookies, key, presession)
        return signed_in_page(identity, key)

    @router.get("/static/login.js", include_in_schema=False)
    def login_script() -> Response:
        return Response(LOGIN_SCRIPT, media_type="text/javascript")

    return router


def sign_in_page(cookies: Cookies, key: bytes, presession: str | None) -> HTMLResponse:
    """The form, with the token bound to the browser's pre-session.

    A browser that already has one keeps it, so a form left open in another tab
    stays valid. Each visit renews the cookie's hour.
    """
    presession = presession or secrets.token_urlsafe(32)
    page = SIGN_IN_PAGE.substitute(csrf_token=csrf.login_token(key, presession))
    response = HTMLResponse(page, headers=_NOT_CACHED)
    cookies.set_presession(response, presession)
    return response


def signed_in_page(identity: SessionIdentity, key: bytes) -> HTMLResponse:
    page = SIGNED_IN_PAGE.substitute(
        login=html.escape(identity.login),
        csrf_token=csrf.session_token(key, identity.session_id),
    )
    return HTMLResponse(page, headers=_NOT_CACHED)

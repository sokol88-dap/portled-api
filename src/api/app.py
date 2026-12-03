"""The FastAPI app factory, which uvicorn calls with ``--factory``
(docs/architecture.md#runtime-processes)."""

from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import timedelta

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from sqlalchemy import Engine
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from src import __version__
from src.api import errors
from src.api.documentation import documentation_router
from src.api.health import readiness_router
from src.api.local_mode import loopback_hosts_only
from src.api.openapi import (
    publish_security_schemes,
    publish_validation_errors_as_envelopes,
)
from src.api.request_id import assign_request_id
from src.api.security_headers import security_headers
from src.auth.cookies import Cookies
from src.auth.pages import login_page_router
from src.auth.rate_limit import LoginThrottle, ThrottleLimits
from src.auth.routes import auth_router
from src.auth.sessions import BrowserSessions, SessionPolicy
from src.auth.tokens import PersonalTokens, TokenPolicy
from src.common.clock import Clock, SystemClock
from src.config import ApiSettings
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork

TITLE = "Portfolio Ledger"
# FastAPI's default, where /docs loads the schema from.
OPENAPI_URL = "/openapi.json"


def create_app(
    settings: ApiSettings | None = None, clock: Clock | None = None
) -> FastAPI:
    """Build the API. Uvicorn passes no arguments, so the settings come from the
    environment and the time from the system clock."""
    if settings is None:
        settings = ApiSettings()
    if clock is None:
        clock = SystemClock()
    engine = create_database_engine(settings.database)
    uow = UnitOfWork(engine)
    key = settings.secret_key.get_secret_value().encode()
    sessions = browser_sessions(settings, uow, clock, key)
    tokens = personal_tokens(settings, uow, clock)
    cookies = Cookies(
        secure=not settings.local_http_mode,
        session_max_age=settings.session.ttl_seconds,
    )
    app = FastAPI(
        title=TITLE,
        version=__version__,
        # /docs is served below, with a content policy of its own. The API has
        # no OAuth2 flow, and ReDoc would need a looser policy.
        docs_url=None,
        redoc_url=None,
        swagger_ui_oauth2_redirect_url=None,
        # A path with an extra trailing slash gets 404, not a redirect. Behind a
        # proxy that ends TLS, the redirect would name http://, and a client that
        # follows a 307 sends the sign-in form again, password included,
        # unencrypted.
        redirect_slashes=False,
        lifespan=disposing(engine),
        middleware=middleware(settings),
        exception_handlers={
            RequestValidationError: errors.invalid_request,
            HTTPException: errors.http_error,
            errors.ApiError: errors.api_error,
        },
    )
    app.include_router(readiness_router(engine))
    app.include_router(documentation_router(TITLE, OPENAPI_URL))
    app.include_router(login_page_router(sessions, cookies, key))
    app.include_router(auth_router(sessions, tokens, cookies, key))
    publish_security_schemes(app, cookies.session_name)
    publish_validation_errors_as_envelopes(app)
    return app


def browser_sessions(
    settings: ApiSettings, uow: UnitOfWork, clock: Clock, key: bytes
) -> BrowserSessions:
    throttle = settings.login_throttle
    limits = ThrottleLimits(
        per_login=throttle.max_failures_per_login,
        per_ip=throttle.max_failures_per_ip,
        window=timedelta(seconds=throttle.window_seconds),
    )
    policy = SessionPolicy(
        lifetime=timedelta(seconds=settings.session.ttl_seconds),
        idle_timeout=timedelta(seconds=settings.session.idle_seconds),
    )
    return BrowserSessions(uow, clock, policy, LoginThrottle(uow, clock, limits, key))


def personal_tokens(
    settings: ApiSettings, uow: UnitOfWork, clock: Clock
) -> PersonalTokens:
    policy = TokenPolicy(
        default_lifetime=timedelta(days=settings.token.default_ttl_days),
        max_lifetime=timedelta(days=settings.token.max_ttl_days),
    )
    return PersonalTokens(uow, clock, policy)


def middleware(settings: ApiSettings) -> list[Middleware]:
    """The first runs first. The request ID comes first, so the line that logs an
    unhandled exception carries it, and the security headers next, so the 500
    that answers it carries them too."""
    stack = [
        Middleware(assign_request_id),
        Middleware(security_headers, over_https=not settings.local_http_mode),
        Middleware(errors.answer_unhandled_errors),
        # Uvicorn runs with --no-proxy-headers, so only these proxies are trusted.
        Middleware(ProxyHeadersMiddleware, trusted_hosts=settings.trusted_proxies),
    ]
    if settings.local_http_mode:
        stack.append(Middleware(loopback_hosts_only))
    return stack


def disposing(
    engine: Engine,
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """A lifespan that closes ``engine``'s connections when the app shuts down."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        yield
        engine.dispose()

    return lifespan

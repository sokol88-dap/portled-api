"""The FastAPI app factory, which uvicorn calls with ``--factory``
(docs/architecture.md#runtime-processes)."""

from collections.abc import AsyncGenerator, Callable, Iterable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import timedelta
from http import HTTPStatus

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from sqlalchemy import Engine
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware

from src import __version__
from src.api import errors
from src.api.documentation import documentation_router
from src.api.health import readiness_router
from src.api.local_mode import loopback_hosts_only
from src.api.openapi import (
    error_responses,
    publish_security_schemes,
    publish_validation_errors_as_envelopes,
)
from src.api.owner_guard import reject_owner_override
from src.api.request_id import assign_request_id
from src.api.security_headers import security_headers
from src.auth.access_tokens import AccessTokenValidator
from src.auth.dependencies import current_user_dependency
from src.auth.identity import CurrentUser
from src.auth.routes import auth_router
from src.auth.signing_keys import SigningKeys
from src.catalog.routes import catalog_router
from src.common.clock import Clock, SystemClock
from src.common.errors import AssetIdentifierExists, InvalidFields, NotFound
from src.config import ApiSettings, OidcSettings
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork
from src.logging import log_as_json

TITLE = "Portfolio Ledger"
# FastAPI's default, where /docs loads the schema from.
OPENAPI_URL = "/openapi.json"


def create_app(
    settings: ApiSettings | None = None, clock: Clock | None = None
) -> FastAPI:
    """Build the API. Uvicorn passes no arguments, so the settings come from the
    environment, the time from the system clock, and the API's own events, such
    as a refused token, go to stdout as JSON."""
    if settings is None:
        log_as_json()
        settings = ApiSettings()
    if clock is None:
        clock = SystemClock()
    engine = create_database_engine(settings.database)
    uow = UnitOfWork(engine)
    current_user = current_user_dependency(
        access_token_validator(settings.oidc, clock),
        uow,
        settings.oidc.required_role,
        settings.oidc.user_clients,
    )
    app = FastAPI(
        title=TITLE,
        version=__version__,
        # Behind a proxy that serves the API under a prefix, Try it out in /docs
        # sends each request, and its token, under that prefix too. Without
        # servers, OpenAPI's default is the root of the host.
        servers=[{"url": settings.public_path}] if settings.public_path else None,
        # /docs and its OAuth2 redirect page are served below, each with a
        # content policy of its own. ReDoc would need a looser policy.
        docs_url=None,
        redoc_url=None,
        swagger_ui_oauth2_redirect_url=None,
        # A path with an extra trailing slash gets 404, not a redirect. Behind a
        # proxy that ends TLS, the redirect would name http://, and a client
        # that follows it would send its access token unencrypted.
        redirect_slashes=False,
        lifespan=disposing(engine),
        middleware=middleware(settings),
        exception_handlers={
            RequestValidationError: errors.invalid_request,
            HTTPException: errors.http_error,
            errors.ApiError: errors.api_error,
            NotFound: errors.not_found,
            InvalidFields: errors.refused_fields,
            AssetIdentifierExists: errors.asset_identifier_exists,
        },
    )
    app.include_router(readiness_router(engine))
    app.include_router(
        documentation_router(
            TITLE,
            OPENAPI_URL,
            settings.oidc.swagger_client_id,
            settings.oidc.issuer,
            settings.public_path,
        )
    )
    app.include_router(
        api_v1_router(
            current_user,
            [auth_router(current_user), catalog_router(current_user, uow, clock)],
        )
    )
    publish_security_schemes(app, settings.oidc.issuer)
    publish_validation_errors_as_envelopes(app)
    return app


def api_v1_router(
    current_user: Callable[[Request], CurrentUser], features: Iterable[APIRouter]
) -> APIRouter:
    """The ``/api/v1`` routes of ``features``.

    Each route authenticates its caller, then refuses an ``owner_id`` in the
    query string, and only then are the query string and the body validated. So a
    request without a token gets ``401`` even if it names an owner. FastAPI reads
    and decodes a body before any dependency, though: a body that isn't valid
    JSON gets ``422`` without a token too (docs/security.md#owner-override).
    FastAPI calls ``current_user`` once per request, and the route that declares
    it gets the same user.
    """
    router = APIRouter(
        dependencies=[Depends(current_user), Depends(reject_owner_override)],
        responses=error_responses(HTTPStatus.UNPROCESSABLE_CONTENT),
    )
    for feature in features:
        router.include_router(feature)
    return router


def access_token_validator(oidc: OidcSettings, clock: Clock) -> AccessTokenValidator:
    keys = SigningKeys(
        discovery_url=oidc.discovery_document_url,
        issuer=oidc.issuer,
        algorithms=oidc.algorithms,
        cache_lifetime=timedelta(seconds=oidc.jwks_cache_seconds),
        timeout=oidc.http_timeout_seconds,
        clock=clock,
    )
    return AccessTokenValidator(
        keys, issuer=oidc.issuer, audience=oidc.audience, algorithms=oidc.algorithms
    )


def middleware(settings: ApiSettings) -> list[Middleware]:
    """The first runs first. The request ID comes first, so the line that logs an
    unhandled exception carries it, and the security headers next, so the 500
    that answers it carries them too."""
    stack = [
        Middleware(assign_request_id),
        Middleware(security_headers, over_https=not settings.local_http_mode),
        Middleware(errors.answer_unhandled_errors),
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

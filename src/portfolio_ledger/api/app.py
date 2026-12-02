"""The FastAPI app factory, which uvicorn calls with ``--factory``
(docs/architecture.md#runtime-processes)."""

from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from sqlalchemy import Engine
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware

from portfolio_ledger import __version__
from portfolio_ledger.api import errors
from portfolio_ledger.api.health import readiness_router
from portfolio_ledger.api.request_id import assign_request_id
from portfolio_ledger.config import ApiSettings
from portfolio_ledger.db.engine import create_database_engine


def create_app(settings: ApiSettings | None = None) -> FastAPI:
    """Build the API. Uvicorn passes no settings, so they come from the environment."""
    if settings is None:
        settings = ApiSettings()
    engine = create_database_engine(settings.database)
    app = FastAPI(
        title="Portfolio Ledger",
        version=__version__,
        lifespan=disposing(engine),
        # The first runs first, so the line that logs an unhandled exception
        # carries the request ID.
        middleware=[
            Middleware(assign_request_id),
            Middleware(errors.answer_unhandled_errors),
        ],
        exception_handlers={
            RequestValidationError: errors.invalid_request,
            HTTPException: errors.http_error,
        },
    )
    app.include_router(readiness_router(engine))
    return app


def disposing(
    engine: Engine,
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """A lifespan that closes ``engine``'s connections when the app shuts down."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        yield
        engine.dispose()

    return lifespan

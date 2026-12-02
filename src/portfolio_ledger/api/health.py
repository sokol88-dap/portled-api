"""``GET /health/ready``: whether the database schema is the one this package
ships (docs/data-model.md#migration-conventions)."""

from importlib.resources import files

from alembic.script import ScriptDirectory
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

PACKAGED_MIGRATIONS = files("portfolio_ledger") / "migrations"

# Alembic keeps its table in schema public (docs/data-model.md#migration-conventions).
SCHEMA_VERSIONS = text("SELECT version_num FROM public.alembic_version")


def readiness_router(engine: Engine) -> APIRouter:
    """The readiness route, which compares ``engine``'s database with the head of
    the packaged migrations."""
    packaged_head = ScriptDirectory(str(PACKAGED_MIGRATIONS)).get_current_head()
    router = APIRouter()

    @router.get("/health/ready")
    def ready() -> JSONResponse:
        if schema_versions(engine) == [packaged_head]:
            return JSONResponse({"status": "ready"})
        return JSONResponse({"status": "starting"}, status_code=503)

    return router


def schema_versions(engine: Engine) -> list[str]:
    """The revisions the database is at. Empty while it can't be reached, or before
    the first migration creates ``alembic_version``."""
    try:
        with engine.connect() as connection:
            return list(connection.scalars(SCHEMA_VERSIONS))
    # Both are expected while the stack starts, and both mean "not ready yet".
    except DBAPIError:
        return []

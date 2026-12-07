"""``GET /health/ready``: whether the database schema is the one this package
ships (docs/data-model.md#migration-conventions)."""

from importlib.resources import files

from alembic.script import ScriptDirectory
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

PACKAGED_MIGRATIONS = files("src") / "migrations"

# Alembic keeps its table in schema public (docs/data-model.md#migration-conventions).
SCHEMA_VERSIONS = text("SELECT version_num FROM public.alembic_version")


def readiness_router(engine: AsyncEngine) -> APIRouter:
    """The readiness route, which compares ``engine``'s database with the head of
    the packaged migrations."""
    packaged_head = ScriptDirectory(str(PACKAGED_MIGRATIONS)).get_current_head()
    router = APIRouter()

    @router.get("/health/ready")
    async def ready() -> JSONResponse:
        if await schema_versions(engine) == [packaged_head]:
            return JSONResponse({"status": "ready"})
        return JSONResponse({"status": "starting"}, status_code=503)

    return router


async def schema_versions(engine: AsyncEngine) -> list[str]:
    """The revisions the database is at. Empty while it can't be reached, or before
    the first migration creates ``alembic_version``."""
    try:
        async with engine.connect() as connection:
            return list(await connection.scalars(SCHEMA_VERSIONS))
    # Both are expected while the stack starts, and both mean "not ready yet".
    # A server that refuses the connection is an OSError on asyncpg, and a
    # DBAPIError on psycopg.
    except DBAPIError, OSError:
        return []

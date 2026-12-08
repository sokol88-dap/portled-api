"""Readiness: the database schema is at this package's migration head."""

from importlib.resources import files

from alembic.script import ScriptDirectory
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

PACKAGED_MIGRATIONS = files("src") / "migrations"

SCHEMA_VERSIONS = text("SELECT version_num FROM public.alembic_version")


def readiness_router(engine: AsyncEngine) -> APIRouter:
    packaged_head = ScriptDirectory(str(PACKAGED_MIGRATIONS)).get_current_head()
    router = APIRouter()

    @router.get("/health/ready")
    async def ready() -> JSONResponse:
        if await schema_versions(engine) == [packaged_head]:
            return JSONResponse({"status": "ready"})
        return JSONResponse({"status": "starting"}, status_code=503)

    return router


async def schema_versions(engine: AsyncEngine) -> list[str]:
    try:
        async with engine.connect() as connection:
            return list(await connection.scalars(SCHEMA_VERSIONS))
    # Expected while the stack starts: asyncpg raises OSError, psycopg DBAPIError.
    except DBAPIError, OSError:
        return []

"""Each xdist worker has its own database (docs/testing.md#database-fixtures)."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


async def test_each_xdist_worker_has_its_own_database(
    api_engine: AsyncEngine, worker_id: str
) -> None:
    async with api_engine.connect() as connection:
        database = await connection.scalar(text("SELECT current_database()"))

    assert database == f"portled_test_{worker_id}"

"""Each xdist worker has its own database (docs/testing.md#database-fixtures)."""

from sqlalchemy import Engine, text


def test_each_xdist_worker_has_its_own_database(
    api_engine: Engine, worker_id: str
) -> None:
    with api_engine.connect() as connection:
        database = connection.scalar(text("SELECT current_database()"))

    assert database == f"portled_test_{worker_id}"

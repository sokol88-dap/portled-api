"""Engines: one per role, built from that role's URL."""

from pydantic import SecretStr

from portfolio_ledger.db.engine import create_database_engine


def test_engine_hides_bound_parameters() -> None:
    # Bound values can be secrets or document text, which logs must never show
    # (docs/security.md#logging-and-secrets). Creating an engine opens no connection.
    url = SecretStr("postgresql+psycopg://portled_api:not-a-real-secret@db/portled")

    engine = create_database_engine(url)

    assert engine.hide_parameters is True

"""Engines: one per role, built from that role's database settings."""

from pydantic import SecretStr
from sqlalchemy import make_url

from portfolio_ledger.config import DatabaseSettings
from portfolio_ledger.db.engine import create_database_engine


def test_engine_hides_bound_parameters() -> None:
    # Bound values can be secrets or document text, which logs must never show
    # (docs/security.md#logging-and-secrets). Creating an engine opens no connection.
    database = DatabaseSettings(
        user="portled_api", password=SecretStr("not-a-real-secret")
    )

    engine = create_database_engine(database)

    assert engine.hide_parameters is True


def test_password_may_hold_any_character() -> None:
    password = "not:a/real@secret?#%"
    database = DatabaseSettings(user="portled_api", password=SecretStr(password))

    url = create_database_engine(database).url

    parsed = make_url(url.render_as_string(hide_password=False))
    assert (parsed.username, parsed.password, parsed.host) == (
        "portled_api",
        password,
        "db",
    )

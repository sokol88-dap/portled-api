"""The app factory, as uvicorn calls it: with no arguments, so its settings come
from the environment."""

import pytest
from pydantic import ValidationError

from portfolio_ledger.api.app import create_app


def test_app_needs_the_database_role_it_signs_in_as(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PORTLED_DATABASE__USER", raising=False)
    monkeypatch.delenv("PORTLED_DATABASE__PASSWORD", raising=False)

    with pytest.raises(ValidationError, match="for ApiSettings"):
        create_app()

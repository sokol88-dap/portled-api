"""Settings: variables from docs/operations.md#environment-variables."""

import pytest
from pydantic import SecretStr

from portfolio_ledger.config import Settings

# The fields Settings has, written as docs/operations.md#environment-variables
# shows them.
DOCUMENTED_DEFAULTS = {"PORTLED_MAX_UPLOAD_BYTES": "26214400"}
SECRETS = ["PORTLED_MIGRATION_DATABASE_URL", "ANTHROPIC_API_KEY"]
NOT_A_REAL_SECRET = "not-a-real-secret"


@pytest.fixture(autouse=True)
def empty_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the developer's own environment out of these tests."""
    for variable in [*DOCUMENTED_DEFAULTS, *SECRETS]:
        monkeypatch.delenv(variable, raising=False)


def field_name(variable: str) -> str:
    return variable.removeprefix("PORTLED_").lower()


def test_settings_has_exactly_the_listed_variables() -> None:
    listed = [*DOCUMENTED_DEFAULTS, *SECRETS]

    assert sorted(Settings.model_fields) == sorted(map(field_name, listed))


@pytest.mark.parametrize(("variable", "default"), DOCUMENTED_DEFAULTS.items())
def test_default_matches_operations_md(variable: str, default: str) -> None:
    value = getattr(Settings(), field_name(variable))

    assert str(value) == default


def test_prefixed_variable_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PORTLED_MAX_UPLOAD_BYTES", "1024")

    assert Settings().max_upload_bytes == 1024


@pytest.mark.parametrize("variable", SECRETS)
def test_secret_is_read_and_hidden(
    monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    monkeypatch.setenv(variable, NOT_A_REAL_SECRET)

    settings = Settings()

    secret = getattr(settings, field_name(variable))
    assert isinstance(secret, SecretStr)
    assert secret.get_secret_value() == NOT_A_REAL_SECRET
    assert NOT_A_REAL_SECRET not in repr(settings)


@pytest.mark.parametrize("variable", SECRETS)
def test_secret_has_no_default(variable: str) -> None:
    assert getattr(Settings(), field_name(variable)) is None


def test_empty_secret_counts_as_not_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")

    assert Settings().anthropic_api_key is None

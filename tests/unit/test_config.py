"""Settings: one class per process, made of groups, reading the variables in
docs/operations.md#environment-variables."""

from collections.abc import Mapping

import pytest
from pydantic import BaseModel, ValidationError

from portfolio_ledger.config import (
    ApiSettings,
    MigrationSettings,
    ProcessSettings,
    WorkerSettings,
)

DATABASE_VARIABLES = [
    "PORTLED_DATABASE__HOST",
    "PORTLED_DATABASE__PORT",
    "PORTLED_DATABASE__NAME",
    "PORTLED_DATABASE__USER",
    "PORTLED_DATABASE__PASSWORD",
]
# The variables each process reads, as docs/operations.md#environment-variables
# lists them.
DOCUMENTED_VARIABLES: dict[type[ProcessSettings], list[str]] = {
    MigrationSettings: DATABASE_VARIABLES,
    ApiSettings: [*DATABASE_VARIABLES, "PORTLED_MAX_UPLOAD_BYTES"],
    WorkerSettings: ["ANTHROPIC_API_KEY"],
}
PROCESSES_WITH_A_DATABASE: list[type[MigrationSettings | ApiSettings]] = [
    MigrationSettings,
    ApiSettings,
]
NOT_A_REAL_SECRET = "not-a-real-secret"
# What Compose gives a process for its role: the user and the password.
ROLE = {
    "PORTLED_DATABASE__USER": "portled_api",
    "PORTLED_DATABASE__PASSWORD": NOT_A_REAL_SECRET,
}


@pytest.fixture(autouse=True)
def empty_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the developer's own environment out of these tests."""
    for variables in DOCUMENTED_VARIABLES.values():
        for variable in variables:
            monkeypatch.delenv(variable, raising=False)


def set_environment(
    monkeypatch: pytest.MonkeyPatch, variables: Mapping[str, str]
) -> None:
    for variable, value in variables.items():
        monkeypatch.setenv(variable, value)


def variables_read_by(settings_class: type[ProcessSettings]) -> list[str]:
    """The environment variables a settings class reads, with its groups expanded."""
    variables: list[str] = []
    for name, field in settings_class.model_fields.items():
        group = field.annotation
        if isinstance(field.validation_alias, str):
            variables.append(field.validation_alias)
        elif isinstance(group, type) and issubclass(group, BaseModel):
            variables += [
                f"PORTLED_{name}__{part}".upper() for part in group.model_fields
            ]
        else:
            variables.append(f"PORTLED_{name}".upper())
    return variables


@pytest.mark.parametrize(
    ("settings_class", "documented"),
    DOCUMENTED_VARIABLES.items(),
    ids=[settings_class.__name__ for settings_class in DOCUMENTED_VARIABLES],
)
def test_each_process_reads_exactly_the_listed_variables(
    settings_class: type[ProcessSettings], documented: list[str]
) -> None:
    assert sorted(variables_read_by(settings_class)) == sorted(documented)


def test_defaults_match_operations_md(monkeypatch: pytest.MonkeyPatch) -> None:
    set_environment(monkeypatch, ROLE)

    settings = ApiSettings()

    database = settings.database
    assert (database.host, database.port, database.name) == (
        "db",
        5432,
        "portled",
    )
    assert settings.max_upload_bytes == 26_214_400


def test_prefixed_variable_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    set_environment(monkeypatch, {**ROLE, "PORTLED_MAX_UPLOAD_BYTES": "1024"})

    assert ApiSettings().max_upload_bytes == 1024


def test_group_variables_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    set_environment(
        monkeypatch,
        {
            **ROLE,
            "PORTLED_DATABASE__HOST": "db.internal",
            "PORTLED_DATABASE__PORT": "6432",
            "PORTLED_DATABASE__NAME": "ledger",
        },
    )

    database = ApiSettings().database

    assert (database.host, database.port, database.name, database.user) == (
        "db.internal",
        6432,
        "ledger",
        "portled_api",
    )


@pytest.mark.parametrize("settings_class", PROCESSES_WITH_A_DATABASE)
def test_database_password_is_read_and_hidden(
    monkeypatch: pytest.MonkeyPatch,
    settings_class: type[MigrationSettings | ApiSettings],
) -> None:
    set_environment(monkeypatch, ROLE)

    settings = settings_class()

    assert settings.database.password.get_secret_value() == NOT_A_REAL_SECRET
    assert NOT_A_REAL_SECRET not in repr(settings)


@pytest.mark.parametrize("settings_class", PROCESSES_WITH_A_DATABASE)
@pytest.mark.parametrize("missing", ["user", "password"])
def test_process_without_its_role_stops_at_start(
    monkeypatch: pytest.MonkeyPatch,
    settings_class: type[MigrationSettings | ApiSettings],
    missing: str,
) -> None:
    set_environment(monkeypatch, ROLE)
    monkeypatch.delenv(f"PORTLED_DATABASE__{missing.upper()}")

    with pytest.raises(ValidationError, match=f"database.{missing}"):
        settings_class()


def test_empty_password_counts_as_not_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(monkeypatch, {**ROLE, "PORTLED_DATABASE__PASSWORD": ""})

    with pytest.raises(ValidationError, match="database.password"):
        ApiSettings()


def test_settings_error_never_shows_the_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Without its user, the group is invalid. Pydantic would quote the values
    # it was given, the password among them.
    monkeypatch.setenv("PORTLED_DATABASE__PASSWORD", NOT_A_REAL_SECRET)

    with pytest.raises(ValidationError) as error:
        ApiSettings()

    assert NOT_A_REAL_SECRET not in str(error.value)


def test_anthropic_api_key_is_read_and_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", NOT_A_REAL_SECRET)

    settings = WorkerSettings()

    assert settings.anthropic_api_key is not None
    assert settings.anthropic_api_key.get_secret_value() == NOT_A_REAL_SECRET
    assert NOT_A_REAL_SECRET not in repr(settings)


def test_anthropic_api_key_has_no_default() -> None:
    assert WorkerSettings().anthropic_api_key is None


def test_empty_anthropic_api_key_counts_as_not_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")

    assert WorkerSettings().anthropic_api_key is None

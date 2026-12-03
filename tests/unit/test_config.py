"""Settings: one class per process, made of groups, reading the variables in
docs/operations.md#environment-variables."""

from collections.abc import Mapping

import pytest
from pydantic import BaseModel, ValidationError

from src.config import (
    ApiSettings,
    CliSettings,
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
    CliSettings: DATABASE_VARIABLES,
    ApiSettings: [
        *DATABASE_VARIABLES,
        "PORTLED_SECRET_KEY",
        "PORTLED_PUBLIC_URL",
        "PORTLED_TRUSTED_PROXIES",
        "PORTLED_MAX_UPLOAD_BYTES",
        "PORTLED_SESSION__TTL_SECONDS",
        "PORTLED_SESSION__IDLE_SECONDS",
        "PORTLED_LOGIN_THROTTLE__MAX_FAILURES_PER_LOGIN",
        "PORTLED_LOGIN_THROTTLE__MAX_FAILURES_PER_IP",
        "PORTLED_LOGIN_THROTTLE__WINDOW_SECONDS",
        "PORTLED_TOKEN__DEFAULT_TTL_DAYS",
        "PORTLED_TOKEN__MAX_TTL_DAYS",
    ],
    WorkerSettings: ["ANTHROPIC_API_KEY"],
}
type ProcessWithADatabase = MigrationSettings | CliSettings | ApiSettings
PROCESSES_WITH_A_DATABASE: list[type[ProcessWithADatabase]] = [
    MigrationSettings,
    CliSettings,
    ApiSettings,
]
# Settings that must be positive, or they would turn a limit off.
POSITIVE_VARIABLES = [
    "PORTLED_SESSION__TTL_SECONDS",
    "PORTLED_SESSION__IDLE_SECONDS",
    "PORTLED_LOGIN_THROTTLE__MAX_FAILURES_PER_LOGIN",
    "PORTLED_LOGIN_THROTTLE__MAX_FAILURES_PER_IP",
    "PORTLED_LOGIN_THROTTLE__WINDOW_SECONDS",
    "PORTLED_TOKEN__DEFAULT_TTL_DAYS",
    "PORTLED_TOKEN__MAX_TTL_DAYS",
]
NOT_A_REAL_SECRET = "not-a-real-secret"
NOT_A_REAL_SECRET_KEY = "not-a-real-secret-key-but-long-enough-for-one"
# What Compose gives a process: the user and the password of its role, and to the
# API also the secret key, which the other processes ignore.
ROLE = {
    "PORTLED_DATABASE__USER": "portled_api",
    "PORTLED_DATABASE__PASSWORD": NOT_A_REAL_SECRET,
    "PORTLED_SECRET_KEY": NOT_A_REAL_SECRET_KEY,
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
    assert settings.public_url == "http://127.0.0.1:8000"
    assert settings.trusted_proxies == ""
    assert (settings.session.ttl_seconds, settings.session.idle_seconds) == (
        28_800,
        1_800,
    )
    throttle = settings.login_throttle
    assert (
        throttle.max_failures_per_login,
        throttle.max_failures_per_ip,
        throttle.window_seconds,
    ) == (5, 30, 900)
    assert (settings.token.default_ttl_days, settings.token.max_ttl_days) == (90, 365)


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


def test_a_group_variable_leaves_the_rest_of_its_group_at_the_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(monkeypatch, {**ROLE, "PORTLED_SESSION__IDLE_SECONDS": "600"})

    session = ApiSettings().session

    assert (session.ttl_seconds, session.idle_seconds) == (28_800, 600)


@pytest.mark.parametrize("settings_class", DOCUMENTED_VARIABLES)
def test_related_settings_form_a_group(settings_class: type[ProcessSettings]) -> None:
    """Settings of one concern share a group, not a prefix of flat names
    (docs/decisions/0016-settings-groups.md). Two flat fields that start with
    the same word are such a family."""
    flat_fields = [
        name
        for name, field in settings_class.model_fields.items()
        if not (
            isinstance(field.annotation, type)
            and issubclass(field.annotation, BaseModel)
        )
    ]
    first_words = [name.partition("_")[0] for name in flat_fields]

    assert len(set(first_words)) == len(first_words), flat_fields


@pytest.mark.parametrize("settings_class", PROCESSES_WITH_A_DATABASE)
def test_database_password_is_read_and_hidden(
    monkeypatch: pytest.MonkeyPatch,
    settings_class: type[ProcessWithADatabase],
) -> None:
    set_environment(monkeypatch, ROLE)

    settings = settings_class()

    assert settings.database.password.get_secret_value() == NOT_A_REAL_SECRET
    assert NOT_A_REAL_SECRET not in repr(settings)


@pytest.mark.parametrize("settings_class", PROCESSES_WITH_A_DATABASE)
@pytest.mark.parametrize("missing", ["user", "password"])
def test_process_without_its_role_stops_at_start(
    monkeypatch: pytest.MonkeyPatch,
    settings_class: type[ProcessWithADatabase],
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


def test_secret_key_is_read_and_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    set_environment(monkeypatch, ROLE)

    settings = ApiSettings()

    assert settings.secret_key.get_secret_value() == NOT_A_REAL_SECRET_KEY
    assert NOT_A_REAL_SECRET_KEY not in repr(settings)


def test_api_without_a_secret_key_stops_at_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(monkeypatch, ROLE)
    monkeypatch.delenv("PORTLED_SECRET_KEY")

    with pytest.raises(ValidationError, match="secret_key"):
        ApiSettings()


def test_a_short_secret_key_is_rejected_without_being_shown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(monkeypatch, {**ROLE, "PORTLED_SECRET_KEY": "too-short-7f3a9c"})

    with pytest.raises(ValidationError, match="secret_key") as error:
        ApiSettings()

    assert "too-short-7f3a9c" not in str(error.value)


@pytest.mark.parametrize(
    ("public_url", "local_http_mode"),
    [
        ("https://ledger.example", False),
        ("http://127.0.0.1:8000", True),
        ("http://localhost:8000", True),
        ("http://[::1]:8000", True),
    ],
)
def test_the_public_url_is_https_or_loopback_http(
    monkeypatch: pytest.MonkeyPatch, public_url: str, local_http_mode: bool
) -> None:
    set_environment(monkeypatch, {**ROLE, "PORTLED_PUBLIC_URL": public_url})

    assert ApiSettings().local_http_mode is local_http_mode


@pytest.mark.parametrize(
    "public_url",
    [
        "http://ledger.example",
        "http://192.168.1.20:8000",
        "http://127.0.0.1.example:8000",
        "ftp://127.0.0.1",
        "127.0.0.1:8000",
        "https:",
        "https://",
        "https://ledger.example:not-a-port",
        "http://127.0.0.1:99999",
    ],
)
def test_any_other_public_url_stops_the_api_at_start(
    monkeypatch: pytest.MonkeyPatch, public_url: str
) -> None:
    set_environment(monkeypatch, {**ROLE, "PORTLED_PUBLIC_URL": public_url})

    with pytest.raises(ValidationError, match="public_url"):
        ApiSettings()


def test_the_cli_needs_no_secret_key(monkeypatch: pytest.MonkeyPatch) -> None:
    set_environment(monkeypatch, ROLE)
    monkeypatch.delenv("PORTLED_SECRET_KEY")

    assert CliSettings().database.user == "portled_api"


@pytest.mark.parametrize("variable", POSITIVE_VARIABLES)
@pytest.mark.parametrize("value", ["0", "-1"])
def test_a_limit_or_lifetime_that_is_not_positive_stops_the_api_at_start(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    set_environment(monkeypatch, {**ROLE, variable: value})
    # Pydantic names a field of a group as group.field.
    field_path = variable.removeprefix("PORTLED_").lower().replace("__", ".")

    with pytest.raises(ValidationError, match=field_path):
        ApiSettings()


def test_a_default_token_lifetime_beyond_the_maximum_stops_the_api_at_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(
        monkeypatch,
        {
            **ROLE,
            "PORTLED_TOKEN__DEFAULT_TTL_DAYS": "31",
            "PORTLED_TOKEN__MAX_TTL_DAYS": "30",
        },
    )

    with pytest.raises(ValidationError, match="token"):
        ApiSettings()


def test_a_default_token_lifetime_equal_to_the_maximum_is_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(
        monkeypatch,
        {
            **ROLE,
            "PORTLED_TOKEN__DEFAULT_TTL_DAYS": "30",
            "PORTLED_TOKEN__MAX_TTL_DAYS": "30",
        },
    )

    token = ApiSettings().token

    assert (token.default_ttl_days, token.max_ttl_days) == (30, 30)

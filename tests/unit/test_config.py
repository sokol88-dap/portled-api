"""Settings: one class per process, made of groups."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import BaseModel, ValidationError

from src.config import (
    ApiSettings,
    CliSettings,
    MigrationSettings,
    OidcSettings,
    ProcessSettings,
    StorageSettings,
)

DATABASE_VARIABLES = [
    "PORTLED_DATABASE__DRIVER",
    "PORTLED_DATABASE__HOST",
    "PORTLED_DATABASE__PORT",
    "PORTLED_DATABASE__NAME",
    "PORTLED_DATABASE__USER",
    "PORTLED_DATABASE__PASSWORD",
]
OIDC_VARIABLES = [
    "PORTLED_OIDC__ISSUER",
    "PORTLED_OIDC__AUDIENCE",
    "PORTLED_OIDC__DISCOVERY_URL",
    "PORTLED_OIDC__ALGORITHMS",
    "PORTLED_OIDC__REQUIRED_ROLE",
    "PORTLED_OIDC__USER_CLIENTS",
    "PORTLED_OIDC__JWKS_CACHE_SECONDS",
    "PORTLED_OIDC__HTTP_TIMEOUT_SECONDS",
    "PORTLED_OIDC__SWAGGER_CLIENT_ID",
]
OBJECT_STORE_VARIABLES = [
    "PORTLED_OBJECT_STORE__ENDPOINT_URL",
    "PORTLED_OBJECT_STORE__REGION",
    "PORTLED_OBJECT_STORE__BUCKET",
    "PORTLED_OBJECT_STORE__ACCESS_KEY_ID",
    "PORTLED_OBJECT_STORE__SECRET_ACCESS_KEY",
    "PORTLED_OBJECT_STORE__PRESIGN_ENDPOINT_URL",
    "PORTLED_OBJECT_STORE__PRESIGN_SECONDS",
]
EXTRACTOR_VARIABLES = [
    "PORTLED_EXTRACTOR__CLIENT_IDS",
    "PORTLED_EXTRACTOR__REQUIRED_ROLE",
]
DOCUMENTED_VARIABLES: dict[type[ProcessSettings], list[str]] = {
    MigrationSettings: DATABASE_VARIABLES,
    CliSettings: [*DATABASE_VARIABLES, *OIDC_VARIABLES],
    StorageSettings: [*DATABASE_VARIABLES, *OBJECT_STORE_VARIABLES],
    ApiSettings: [
        *DATABASE_VARIABLES,
        *OIDC_VARIABLES,
        *OBJECT_STORE_VARIABLES,
        *EXTRACTOR_VARIABLES,
        "PORTLED_JOBS__LEASE_SECONDS",
        "PORTLED_JOBS__MAX_TECHNICAL_FAILURES",
        "PORTLED_JOBS__RETRY_BASE_SECONDS",
        "PORTLED_JOBS__RETRY_MAX_SECONDS",
        "PORTLED_PUBLIC_URL",
        "PORTLED_MAX_UPLOAD_BYTES",
        "PORTLED_LOCAL_HOST_ALIASES",
    ],
}
type ProcessWithADatabase = (
    MigrationSettings | CliSettings | StorageSettings | ApiSettings
)
PROCESSES_WITH_A_DATABASE: list[type[ProcessWithADatabase]] = [
    MigrationSettings,
    CliSettings,
    StorageSettings,
    ApiSettings,
]
type ProcessWithAStore = StorageSettings | ApiSettings
PROCESSES_WITH_A_STORE: list[type[ProcessWithAStore]] = [StorageSettings, ApiSettings]
POSITIVE_VARIABLES = [
    "PORTLED_OIDC__JWKS_CACHE_SECONDS",
    "PORTLED_OIDC__HTTP_TIMEOUT_SECONDS",
    "PORTLED_OBJECT_STORE__PRESIGN_SECONDS",
]
NOT_A_REAL_SECRET = "not-a-real-secret"
ISSUER = "https://auth.portled.example/realms/portled"
STORE_SECRET = "not-a-real-store-secret"
ROLE = {
    "PORTLED_DATABASE__USER": "portled_api",
    "PORTLED_DATABASE__PASSWORD": NOT_A_REAL_SECRET,
    "PORTLED_OIDC__ISSUER": ISSUER,
    "PORTLED_OBJECT_STORE__ENDPOINT_URL": "http://portled-objectstore:3900",
    "PORTLED_OBJECT_STORE__REGION": "garage",
    "PORTLED_OBJECT_STORE__BUCKET": "portled-originals",
    "PORTLED_OBJECT_STORE__ACCESS_KEY_ID": "portled-api",
    "PORTLED_OBJECT_STORE__SECRET_ACCESS_KEY": STORE_SECRET,
}


@pytest.fixture(autouse=True)
def empty_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for variables in DOCUMENTED_VARIABLES.values():
        for variable in variables:
            monkeypatch.delenv(variable, raising=False)


def set_environment(
    monkeypatch: pytest.MonkeyPatch, variables: Mapping[str, str]
) -> None:
    for variable, value in variables.items():
        monkeypatch.setenv(variable, value)


def variables_read_by(settings_class: type[ProcessSettings]) -> list[str]:
    variables: list[str] = []
    for name, field in settings_class.model_fields.items():
        group = field.annotation
        if isinstance(group, type) and issubclass(group, BaseModel):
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
    assert (database.driver, database.host, database.port, database.name) == (
        "asyncpg",
        "db",
        5432,
        "portled",
    )
    assert settings.max_upload_bytes == 26_214_400
    assert settings.public_url == "http://127.0.0.1:8000"
    oidc = settings.oidc
    assert (oidc.audience, oidc.discovery_url, oidc.algorithms) == (
        "portled-api",
        None,
        ["RS256"],
    )
    assert (oidc.required_role, oidc.swagger_client_id) == (
        "portled-user",
        "portled-swagger",
    )
    assert oidc.user_clients == ["portled-swagger", "portled-cli", "portled-ui"]
    assert (oidc.jwks_cache_seconds, oidc.http_timeout_seconds) == (300, 5)
    store = settings.object_store
    assert (store.presign_endpoint_url, store.presign_seconds) == (None, 300)
    assert settings.extractor.client_ids == ["portled-doc-extractor"]
    assert settings.extractor.required_role == "portled-extractor"
    assert settings.jobs.lease_seconds == 120
    assert settings.local_host_aliases == []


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


def test_the_optional_psycopg_driver_may_be_chosen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(monkeypatch, {**ROLE, "PORTLED_DATABASE__DRIVER": "psycopg"})

    assert ApiSettings().database.driver == "psycopg"


def test_an_unknown_database_driver_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(monkeypatch, {**ROLE, "PORTLED_DATABASE__DRIVER": "psycopg2"})

    with pytest.raises(ValidationError, match="database.driver"):
        ApiSettings()


def test_a_group_variable_leaves_the_rest_of_its_group_at_the_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(monkeypatch, {**ROLE, "PORTLED_OIDC__JWKS_CACHE_SECONDS": "60"})

    oidc = ApiSettings().oidc

    assert (oidc.issuer, oidc.jwks_cache_seconds, oidc.http_timeout_seconds) == (
        ISSUER,
        60,
        5,
    )


@pytest.mark.parametrize("settings_class", DOCUMENTED_VARIABLES)
def test_related_settings_form_a_group(settings_class: type[ProcessSettings]) -> None:
    """Two flat fields that start with the same word should be a group (ADR-0016)."""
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


@pytest.mark.parametrize("settings_class", PROCESSES_WITH_A_STORE)
def test_the_object_store_is_read_and_its_secret_hidden(
    monkeypatch: pytest.MonkeyPatch, settings_class: type[ProcessWithAStore]
) -> None:
    set_environment(monkeypatch, ROLE)

    store = settings_class().object_store

    assert (store.endpoint_url, store.region, store.bucket, store.access_key_id) == (
        "http://portled-objectstore:3900",
        "garage",
        "portled-originals",
        "portled-api",
    )
    assert store.secret_access_key.get_secret_value() == STORE_SECRET
    assert STORE_SECRET not in repr(settings_class())


@pytest.mark.parametrize("settings_class", PROCESSES_WITH_A_STORE)
@pytest.mark.parametrize(
    "missing",
    [
        name.lower()
        for name in (
            "ENDPOINT_URL",
            "REGION",
            "BUCKET",
            "ACCESS_KEY_ID",
            "SECRET_ACCESS_KEY",
        )
    ],
)
def test_a_process_without_its_object_store_stops_at_start(
    monkeypatch: pytest.MonkeyPatch,
    settings_class: type[ProcessWithAStore],
    missing: str,
) -> None:
    """Every store setting is given: the region and bucket are the store's own."""
    set_environment(monkeypatch, ROLE)
    monkeypatch.delenv(f"PORTLED_OBJECT_STORE__{missing.upper()}")

    with pytest.raises(ValidationError, match=f"object_store.{missing}"):
        settings_class()


@pytest.mark.parametrize(
    "endpoint_url",
    ["ftp://portled-objectstore:3900", "portled-objectstore:3900", "http://"],
    ids=["not-http", "no-scheme", "no-host"],
)
def test_an_object_store_endpoint_that_is_not_http_stops_at_start(
    monkeypatch: pytest.MonkeyPatch, endpoint_url: str
) -> None:
    set_environment(
        monkeypatch, {**ROLE, "PORTLED_OBJECT_STORE__ENDPOINT_URL": endpoint_url}
    )

    with pytest.raises(ValidationError, match="object_store.endpoint_url"):
        ApiSettings()


def test_an_object_store_error_never_shows_its_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(monkeypatch, {**ROLE, "PORTLED_OBJECT_STORE__BUCKET": ""})

    with pytest.raises(ValidationError) as error:
        ApiSettings()

    assert STORE_SECRET not in str(error.value)


def test_empty_password_counts_as_not_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(monkeypatch, {**ROLE, "PORTLED_DATABASE__PASSWORD": ""})

    with pytest.raises(ValidationError, match="database.password"):
        ApiSettings()


def test_settings_error_never_shows_the_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PORTLED_DATABASE__PASSWORD", NOT_A_REAL_SECRET)

    with pytest.raises(ValidationError) as error:
        ApiSettings()

    assert NOT_A_REAL_SECRET not in str(error.value)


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


def test_the_cli_names_identities_of_the_configured_issuer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(monkeypatch, ROLE)

    assert CliSettings().oidc.issuer == ISSUER


@pytest.mark.parametrize("settings_class", [ApiSettings, CliSettings])
def test_a_process_without_an_issuer_stops_at_start(
    monkeypatch: pytest.MonkeyPatch, settings_class: type[ApiSettings | CliSettings]
) -> None:
    set_environment(monkeypatch, ROLE)
    monkeypatch.delenv("PORTLED_OIDC__ISSUER")

    with pytest.raises(ValidationError, match="oidc"):
        settings_class()


def test_the_migrator_needs_no_identity_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(monkeypatch, ROLE)
    monkeypatch.delenv("PORTLED_OIDC__ISSUER")

    assert MigrationSettings().database.user == "portled_api"


@pytest.mark.parametrize(
    "issuer",
    [
        "http://auth.portled.example/realms/portled",
        "auth.portled.example/realms/portled",
        "https://",
    ],
    ids=["plain-http", "no-scheme", "no-host"],
)
def test_an_issuer_that_is_not_https_or_loopback_http_stops_at_start(
    monkeypatch: pytest.MonkeyPatch, issuer: str
) -> None:
    set_environment(monkeypatch, {**ROLE, "PORTLED_OIDC__ISSUER": issuer})

    with pytest.raises(ValidationError, match="oidc.issuer"):
        ApiSettings()


def test_a_loopback_http_issuer_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    issuer = "http://localhost:8080/realms/portled"
    set_environment(monkeypatch, {**ROLE, "PORTLED_OIDC__ISSUER": issuer})

    assert ApiSettings().oidc.issuer == issuer


def test_discovery_defaults_to_the_issuers_own_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(monkeypatch, ROLE)

    assert ApiSettings().oidc.discovery_document_url == (
        f"{ISSUER}/.well-known/openid-configuration"
    )


def test_discovery_can_be_read_from_a_private_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In Compose, the API reaches the provider by its service name."""
    url = "http://keycloak:8080/realms/portled/.well-known/openid-configuration"
    set_environment(monkeypatch, {**ROLE, "PORTLED_OIDC__DISCOVERY_URL": url})

    assert ApiSettings().oidc.discovery_document_url == url


@pytest.mark.parametrize("url", ["file:///etc/jwks.json", "keycloak:8080/realms"])
def test_a_discovery_url_that_is_not_http_stops_at_start(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    set_environment(monkeypatch, {**ROLE, "PORTLED_OIDC__DISCOVERY_URL": url})

    with pytest.raises(ValidationError, match="oidc.discovery_url"):
        ApiSettings()


def test_the_allowed_algorithms_are_read_as_a_json_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(
        monkeypatch, {**ROLE, "PORTLED_OIDC__ALGORITHMS": '["RS256", "ES256"]'}
    )

    assert ApiSettings().oidc.algorithms == ["RS256", "ES256"]


@pytest.mark.parametrize(
    "algorithms", ['["HS256"]', '["none"]', '["RS256", "HS512"]', "[]"]
)
def test_only_asymmetric_algorithms_are_allowed(
    monkeypatch: pytest.MonkeyPatch, algorithms: str
) -> None:
    set_environment(monkeypatch, {**ROLE, "PORTLED_OIDC__ALGORITHMS": algorithms})

    with pytest.raises(ValidationError, match="oidc.algorithms"):
        ApiSettings()


@pytest.mark.parametrize("variable", POSITIVE_VARIABLES)
@pytest.mark.parametrize("value", ["0", "-1"])
def test_a_lifetime_or_timeout_that_is_not_positive_stops_the_api_at_start(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    set_environment(monkeypatch, {**ROLE, variable: value})
    field_path = variable.removeprefix("PORTLED_").lower().replace("__", ".")

    with pytest.raises(ValidationError, match=field_path):
        ApiSettings()


@pytest.mark.parametrize(
    "client_id", ["", "portled swagger", "x</script><script>alert(1)</script>"]
)
def test_a_documentation_client_id_that_could_break_its_page_stops_at_start(
    monkeypatch: pytest.MonkeyPatch, client_id: str
) -> None:
    """/docs writes the client ID into its inline script."""
    set_environment(
        monkeypatch, {**ROLE, "PORTLED_OIDC__SWAGGER_CLIENT_ID": client_id or " "}
    )

    with pytest.raises(ValidationError, match="oidc.swagger_client_id"):
        ApiSettings()


def test_the_documentation_client_must_be_a_user_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every token it gets would be refused otherwise."""
    set_environment(monkeypatch, {**ROLE, "PORTLED_OIDC__USER_CLIENTS": '["web-bff"]'})

    with pytest.raises(ValidationError, match="user_clients"):
        ApiSettings()


def test_empty_identity_provider_variables_keep_their_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compose passes every optional one, empty when .env leaves it empty."""
    optional = [name for name in OIDC_VARIABLES if name != "PORTLED_OIDC__ISSUER"]
    set_environment(monkeypatch, {**ROLE, **dict.fromkeys(optional, "")})

    assert ApiSettings().oidc == OidcSettings(issuer=ISSUER)


def test_the_user_clients_are_read_as_a_json_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clients = '["portled-swagger", "portled-web-bff"]'
    set_environment(monkeypatch, {**ROLE, "PORTLED_OIDC__USER_CLIENTS": clients})

    assert ApiSettings().oidc.user_clients == ["portled-swagger", "portled-web-bff"]


@pytest.mark.parametrize(
    "public_url",
    [
        "http://127.0.0.1:8000/",
        "https://ledger.example/",
        "https://ledger.example/ledger/",
    ],
)
def test_a_public_url_with_a_trailing_slash_stops_the_api_at_start(
    monkeypatch: pytest.MonkeyPatch, public_url: str
) -> None:
    """Keycloak matches the docs callback exactly, so a slash would break sign-in."""
    set_environment(monkeypatch, {**ROLE, "PORTLED_PUBLIC_URL": public_url})

    with pytest.raises(ValidationError, match="public_url"):
        ApiSettings()


@pytest.mark.parametrize(
    "public_url",
    [
        "https://ledger.example//elsewhere.example/ledger",
        "https://ledger.example/ledger//api",
        "https://ledger.example/ledger?team=a",
        "https://ledger.example/ledger?",
        "https://ledger.example/ledger#docs",
        "https://ledger.example/team a",
        "https://ledger.example/%2F%2Felsewhere.example",
        "https://ledger.example/ledger/..",
        "https://ledger.example/.",
    ],
    ids=[
        "another-host",
        "empty-segment",
        "query",
        "empty-query",
        "fragment",
        "space",
        "escaped-slashes",
        "dot-dot",
        "dot",
    ],
)
def test_a_public_url_whose_path_is_not_a_plain_prefix_stops_the_api_at_start(
    monkeypatch: pytest.MonkeyPatch, public_url: str
) -> None:
    """``//elsewhere.example/ledger`` in the OpenAPI server would name another host."""
    set_environment(monkeypatch, {**ROLE, "PORTLED_PUBLIC_URL": public_url})

    with pytest.raises(ValidationError, match="public_url"):
        ApiSettings()


@pytest.mark.parametrize(
    ("public_url", "public_path"),
    [
        ("http://127.0.0.1:8000", ""),
        ("https://ledger.example/ledger", "/ledger"),
        ("https://ledger.example/team-a/ledger_2.v~1", "/team-a/ledger_2.v~1"),
    ],
)
def test_the_public_path_is_the_prefix_the_api_is_served_under(
    monkeypatch: pytest.MonkeyPatch, public_url: str, public_path: str
) -> None:
    set_environment(monkeypatch, {**ROLE, "PORTLED_PUBLIC_URL": public_url})

    assert ApiSettings().public_path == public_path


def test_presigned_urls_are_signed_for_the_endpoint_unless_another_is_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(monkeypatch, ROLE)
    default = ApiSettings().object_store
    set_environment(
        monkeypatch,
        {"PORTLED_OBJECT_STORE__PRESIGN_ENDPOINT_URL": "https://store.example"},
    )
    other = ApiSettings().object_store

    assert (default.presign_endpoint, other.presign_endpoint) == (
        "http://portled-objectstore:3900",
        "https://store.example",
    )


def test_a_presign_endpoint_that_is_not_http_stops_at_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(
        monkeypatch,
        {**ROLE, "PORTLED_OBJECT_STORE__PRESIGN_ENDPOINT_URL": "store.example:3900"},
    )

    with pytest.raises(ValidationError, match="object_store.presign_endpoint_url"):
        ApiSettings()


def test_the_extractor_clients_are_read_as_a_json_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(
        monkeypatch,
        {**ROLE, "PORTLED_EXTRACTOR__CLIENT_IDS": '["extractor-a", "extractor-b"]'},
    )

    assert ApiSettings().extractor.client_ids == ["extractor-a", "extractor-b"]


@pytest.mark.parametrize(
    ("user_clients", "extractor_clients"),
    [
        ('["portled-swagger", "portled-cli"]', '["portled-cli"]'),
        ('["portled-swagger", "portled-doc-extractor"]', '["portled-doc-extractor"]'),
    ],
    ids=["person-client-as-extractor", "extractor-as-person-client"],
)
def test_a_client_in_both_lists_stops_the_api_at_start(
    monkeypatch: pytest.MonkeyPatch, user_clients: str, extractor_clients: str
) -> None:
    """A person would reach /internal/v1, or the extractor a user (ADR-0022)."""
    set_environment(
        monkeypatch,
        {
            **ROLE,
            "PORTLED_OIDC__USER_CLIENTS": user_clients,
            "PORTLED_EXTRACTOR__CLIENT_IDS": extractor_clients,
        },
    )

    with pytest.raises(ValidationError, match="both a user client and an extractor"):
        ApiSettings()


@pytest.mark.parametrize("lease_seconds", ["9", "0", "-120"])
def test_a_lease_shorter_than_the_contract_allows_stops_the_api_at_start(
    monkeypatch: pytest.MonkeyPatch, lease_seconds: str
) -> None:
    """The contract's ``LeaseGrant`` promises at least 10 seconds."""
    set_environment(monkeypatch, {**ROLE, "PORTLED_JOBS__LEASE_SECONDS": lease_seconds})

    with pytest.raises(ValidationError, match="jobs.lease_seconds"):
        ApiSettings()


@pytest.mark.parametrize(
    "field", ["max_technical_failures", "retry_base_seconds", "retry_max_seconds"]
)
def test_a_retry_setting_below_one_stops_the_api_at_start(
    monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    """No retries at all, or no wait, would fail or spin every job at once."""
    set_environment(monkeypatch, {**ROLE, f"PORTLED_JOBS__{field.upper()}": "0"})

    with pytest.raises(ValidationError, match=f"jobs.{field}"):
        ApiSettings()


def test_the_retry_settings_default_to_five_failures_and_30_seconds_to_an_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(monkeypatch, ROLE)

    jobs = ApiSettings().jobs

    assert (
        jobs.max_technical_failures,
        jobs.retry_base_seconds,
        jobs.retry_max_seconds,
    ) == (5, 30, 3600)


REPO_ROOT = Path(__file__).parents[2]


def test_compose_and_the_example_pass_on_every_job_setting() -> None:
    """Compose passes a variable to a container only when ``compose.yaml`` names
    it (docs/operations.md#environment-variables)."""
    compose: dict[str, Any] = yaml.safe_load(
        (REPO_ROOT / "deploy" / "docker" / "compose.yaml").read_text(encoding="utf-8")
    )
    passed = set(compose["services"]["api"]["environment"])
    example = {
        line.partition("=")[0]
        for line in (REPO_ROOT / ".env.example").read_text(encoding="utf-8").split("\n")
        if line and not line.startswith("#")
    }
    jobs = [
        variable
        for variable in DOCUMENTED_VARIABLES[ApiSettings]
        if variable.startswith("PORTLED_JOBS__")
    ]

    assert [
        (variable, variable in passed, variable in example) for variable in jobs
    ] == [(variable, True, True) for variable in jobs]


def test_the_realm_file_holds_no_secret() -> None:
    """Keycloak generates the secret of each confidential client on import."""
    path = REPO_ROOT / "deploy" / "keycloak" / "import" / "portled-realm.json"
    text = path.read_text(encoding="utf-8")

    confidential = [
        client["clientId"]
        for client in json.loads(text)["clients"]
        if not client["publicClient"]
    ]
    # A boolean, so a failure never prints the file with the secret in it.
    holds_a_secret = '"secret"' in text
    assert confidential == ["portled-ui", "portled-doc-extractor"]
    assert not holds_a_secret


def test_the_local_host_aliases_are_read_as_a_json_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_environment(
        monkeypatch, {**ROLE, "PORTLED_LOCAL_HOST_ALIASES": '["portled-api", "api2"]'}
    )

    assert ApiSettings().local_host_aliases == ["portled-api", "api2"]


@pytest.mark.parametrize(
    "alias",
    [
        "portled-api.example",
        "portled-api.",
        "",
        "-portled",
        "portled-",
        "portled_api",
        "portled api",
        "a" * 64,
        "[::2]",
        "10.0.0.2",
    ],
    ids=[
        "domain",
        "trailing-dot",
        "empty",
        "leading-hyphen",
        "trailing-hyphen",
        "underscore",
        "space",
        "too-long",
        "ipv6",
        "ipv4",
    ],
)
def test_a_local_host_alias_that_is_not_one_dns_label_stops_the_api_at_start(
    monkeypatch: pytest.MonkeyPatch, alias: str
) -> None:
    """A name with a dot could be a domain a browser is sent to (ADR-0022)."""
    set_environment(
        monkeypatch, {**ROLE, "PORTLED_LOCAL_HOST_ALIASES": json.dumps([alias])}
    )

    with pytest.raises(ValidationError, match="local_host_aliases"):
        ApiSettings()

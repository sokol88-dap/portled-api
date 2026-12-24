"""Settings read from the environment, one class per process (ADR-0016)."""

import re
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# One DNS label (RFC 1123): no dot, so never a name under a public domain.
_DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_PATH_PREFIX = re.compile(r"(?:/(?!\.{1,2}(?:/|$))[A-Za-z0-9._~-]+)*")
# A symmetric algorithm would need a secret shared with the provider.
ASYMMETRIC_ALGORITHMS = frozenset(
    {
        "RS256",
        "RS384",
        "RS512",
        "PS256",
        "PS384",
        "PS512",
        "ES256",
        "ES384",
        "ES512",
        "EdDSA",
    }
)


type DatabaseDriver = Literal["asyncpg", "psycopg"]


def http_or_https(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("must be an http:// or https:// URL that names a host")
    return url


def https_or_loopback_http(url: str) -> str:
    parts = urlsplit(url)
    try:
        # Reading the port validates it.
        _ = parts.port
    except ValueError:
        raise ValueError("has a port that isn't valid") from None
    if not parts.hostname:
        raise ValueError("must name a host")
    if parts.scheme == "https" or (
        parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS
    ):
        return url
    raise ValueError("must be an https:// URL, or http:// on a loopback address")


class DatabaseSettings(BaseModel):
    # Validation errors would otherwise quote the password.
    model_config = ConfigDict(hide_input_in_errors=True)

    driver: DatabaseDriver = "asyncpg"
    host: str = "db"
    port: int = 5432
    name: str = "portled"
    user: str
    password: SecretStr


class OidcSettings(BaseModel):
    """Trusted configuration: none of it is ever taken from a token."""

    issuer: str
    audience: str = "portled-api"
    discovery_url: str | None = None
    algorithms: list[str] = ["RS256"]
    required_role: str = "portled-user"
    # Only these clients' tokens, by client_id or else azp, reach a user.
    user_clients: list[str] = ["portled-swagger", "portled-cli", "portled-ui"]
    jwks_cache_seconds: PositiveInt = 300
    http_timeout_seconds: PositiveInt = 5
    # /docs writes it into an inline script, hence the character set.
    swagger_client_id: str = Field(
        default="portled-swagger", pattern=r"^[A-Za-z0-9._:-]{1,255}$"
    )

    @field_validator("issuer")
    @classmethod
    def _issuer_is_https_or_loopback_http(cls, issuer: str) -> str:
        return https_or_loopback_http(issuer)

    @field_validator("discovery_url")
    @classmethod
    def _discovery_url_is_http_or_https(cls, url: str | None) -> str | None:
        """Plain HTTP is allowed on a private network, such as Compose's."""
        return None if url is None else http_or_https(url)

    @field_validator("algorithms")
    @classmethod
    def _only_asymmetric_algorithms(cls, algorithms: list[str]) -> list[str]:
        if not algorithms:
            raise ValueError("must name at least one algorithm")
        if unsupported := sorted(set(algorithms) - ASYMMETRIC_ALGORITHMS):
            raise ValueError(f"must be asymmetric JWS algorithms, not {unsupported}")
        return algorithms

    @model_validator(mode="after")
    def _the_documentation_signs_in_as_a_user_client(self) -> Self:
        """Tokens of the documentation's client would otherwise all be refused."""
        if self.swagger_client_id not in self.user_clients:
            raise ValueError("user_clients must include swagger_client_id")
        return self

    @property
    def discovery_document_url(self) -> str:
        return self.discovery_url or (
            f"{self.issuer.rstrip('/')}/.well-known/openid-configuration"
        )


class ObjectStoreSettings(BaseModel):
    """The private bucket of originals, and the API's key to it, which may use that
    bucket only (docs/operations.md#object-storage)."""

    # Validation errors would otherwise quote the secret.
    model_config = ConfigDict(hide_input_in_errors=True)

    endpoint_url: str
    region: str
    bucket: str
    access_key_id: str
    secret_access_key: SecretStr
    # Where the extractor reaches the store, if not at the endpoint.
    presign_endpoint_url: str | None = None
    presign_seconds: PositiveInt = 300

    @field_validator("endpoint_url")
    @classmethod
    def _endpoint_is_http_or_https(cls, url: str) -> str:
        """Plain HTTP is allowed on a private network, such as Compose's."""
        return http_or_https(url)

    @field_validator("presign_endpoint_url")
    @classmethod
    def _presign_endpoint_is_http_or_https(cls, url: str | None) -> str | None:
        return None if url is None else http_or_https(url)

    @property
    def presign_endpoint(self) -> str:
        """The host a presigned URL is signed for, so the extractor must use it."""
        return self.presign_endpoint_url or self.endpoint_url


class ExtractorAccessSettings(BaseModel):
    """Which clients' tokens reach ``/internal/v1`` (ADR-0022)."""

    client_ids: list[str] = ["portled-doc-extractor"]
    required_role: str = "portled-extractor"


class JobSettings(BaseModel):
    # The contract's LeaseGrant promises at least 10 seconds.
    lease_seconds: int = Field(default=120, ge=10)
    max_technical_failures: int = Field(default=5, ge=1)
    retry_base_seconds: int = Field(default=30, ge=1)
    retry_max_seconds: int = Field(default=3600, ge=1)


class ProcessSettings(BaseSettings):
    """``PORTLED_<FIELD>``, plus ``__<FIELD>`` in a group. Empty means not given.

    ``Field(default=...)`` marks a required group that type checkers see as having
    a default, so ``ApiSettings()`` type-checks and the environment fills it.
    """

    model_config = SettingsConfigDict(
        env_prefix="PORTLED_",
        env_nested_delimiter="__",
        env_ignore_empty=True,
        hide_input_in_errors=True,
    )


class MigrationSettings(ProcessSettings):
    """The ``migrate`` service and ``users list``, as ``portled_migrator``."""

    database: DatabaseSettings = Field(default=...)


class StorageSettings(ProcessSettings):
    """``storage sweep`` and ``storage verify``, as ``portled_migrator``, which alone
    may list users."""

    database: DatabaseSettings = Field(default=...)
    object_store: ObjectStoreSettings = Field(default=...)


class CliSettings(ProcessSettings):
    """``users disable`` and ``users link``, as ``portled_api``."""

    database: DatabaseSettings = Field(default=...)
    oidc: OidcSettings = Field(default=...)


class ApiSettings(ProcessSettings):
    """The ``api`` service, which signs in as ``portled_api``."""

    database: DatabaseSettings = Field(default=...)
    oidc: OidcSettings = Field(default=...)
    object_store: ObjectStoreSettings = Field(default=...)
    extractor: ExtractorAccessSettings = Field(default_factory=ExtractorAccessSettings)
    jobs: JobSettings = Field(default_factory=JobSettings)
    public_url: str = "http://127.0.0.1:8000"
    max_upload_bytes: int = 26_214_400
    # Names local HTTP mode also serves, such as the API's on a Docker network.
    local_host_aliases: list[str] = []

    @field_validator("public_url")
    @classmethod
    def _https_or_loopback_http(cls, public_url: str) -> str:
        """HTTP only on loopback, so tokens never cross a network in clear. No
        trailing slash: Keycloak matches the docs callback URL exactly."""
        if public_url.endswith("/"):
            raise ValueError("must not end with a slash")
        return https_or_loopback_http(public_url)

    @field_validator("public_url")
    @classmethod
    def _path_is_a_plain_prefix(cls, public_url: str) -> str:
        """The path goes verbatim into OpenAPI and the docs callback, so it can't
        name another host, as ``//elsewhere.example`` would."""
        if (
            "?" in public_url
            or "#" in public_url
            or not _PATH_PREFIX.fullmatch(urlsplit(public_url).path)
        ):
            raise ValueError(
                "may have a path such as /ledger, of letters, digits and -._~, "
                "but no query or fragment"
            )
        return public_url

    @field_validator("local_host_aliases")
    @classmethod
    def _each_alias_is_one_dns_label(cls, aliases: list[str]) -> list[str]:
        """A name with a dot could be a domain a browser is sent to (ADR-0022)."""
        if any(_DNS_LABEL.fullmatch(alias) is None for alias in aliases):
            raise ValueError("each alias must be one DNS label, with no dot")
        return aliases

    @model_validator(mode="after")
    def _no_client_acts_both_for_a_person_and_as_the_extractor(self) -> Self:
        """A person would reach /internal/v1, or the extractor a user."""
        if both := sorted(set(self.oidc.user_clients) & set(self.extractor.client_ids)):
            raise ValueError(
                f"{both} may not be both a user client and an extractor client"
            )
        return self

    @property
    def local_http_mode(self) -> bool:
        return urlsplit(self.public_url).scheme == "http"

    @property
    def public_path(self) -> str:
        return urlsplit(self.public_url).path

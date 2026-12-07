"""Settings read from the environment (docs/operations.md#environment-variables).

Each process has its own settings class, made of groups such as
``DatabaseSettings``. A process reads only its own class, so it never sees the
settings of another process. A class has a field only while code uses it by name.

Two or more settings of one concern form a group, and a setting with no siblings
stays a flat field (docs/decisions/0016-settings-groups.md).
"""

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

# The host names local HTTP mode serves (docs/security.md#local-http-mode).
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# The path a proxy serves the API under: none, or segments such as /ledger, of
# letters, digits and -._~, none of them . or .. alone.
_PATH_PREFIX = re.compile(r"(?:/(?!\.{1,2}(?:/|$))[A-Za-z0-9._~-]+)*")
# The asymmetric JWS algorithms an access token may be signed with
# (docs/security.md#access-tokens). A symmetric one would need a secret shared
# with the identity provider, and "none" signs nothing.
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


# The drivers SQLAlchemy reaches PostgreSQL through. asyncpg is the default.
# An image holds only the driver it was built with, and names it in this
# setting (docs/decisions/0018-async-sqlalchemy-with-asyncpg.md).
type DatabaseDriver = Literal["asyncpg", "psycopg"]


def https_or_loopback_http(url: str) -> str:
    """Return ``url`` if it is an ``https://`` URL, or ``http://`` on a loopback
    host, and names a host and a valid port, if any. Raise ``ValueError`` if not."""
    parts = urlsplit(url)
    try:
        # Reading the port checks it: a port that isn't a number from 0 to
        # 65535 raises ValueError.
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
    """The PostgreSQL database, and the role this process signs in as.

    Every process reads the same variables, and each one is given the user and
    password of its own role (docs/data-model.md#roles-bootstrap-and-grants).
    """

    # A validation error would otherwise quote the values it was given,
    # the password among them.
    model_config = ConfigDict(hide_input_in_errors=True)

    driver: DatabaseDriver = "asyncpg"
    host: str = "db"
    port: int = 5432
    name: str = "portled"
    user: str
    password: SecretStr


class OidcSettings(BaseModel):
    """The OpenID Connect provider whose access tokens the API accepts
    (docs/security.md#access-tokens). Every value here is trusted configuration:
    none of it is ever taken from a token."""

    # Compared exactly with the iss claim and with the issuer of the discovery
    # document. Browsers see it too, so it is https, or http on loopback.
    issuer: str
    # The aud value that names this API. A token meant for another API lacks it.
    audience: str = "portled-api"
    # Where the API itself reads the discovery document, when that differs from
    # the issuer's address, as inside Compose. Defaults to the issuer's.
    discovery_url: str | None = None
    algorithms: list[str] = ["RS256"]
    # The role an identity needs to use Portled at all.
    required_role: str = "portled-user"
    # The clients whose tokens act for a person, by the token's client_id, or
    # azp without one. Only their tokens reach or provision a user: a service's
    # client never does, whatever roles it holds (docs/security.md#local-users).
    user_clients: list[str] = ["portled-swagger", "portled-cli"]
    # How long the signing keys are used before they are fetched again.
    jwks_cache_seconds: PositiveInt = 300
    # The longest one request to the provider may take.
    http_timeout_seconds: PositiveInt = 5
    # The public client the API documentation signs in with. The /docs page
    # writes it into its inline script, so it may hold only these characters.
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
        """Plain HTTP is allowed for a provider reached over a private network,
        such as Compose's (docs/operations.md#identity-provider)."""
        if url is None:
            return None
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("must be an http:// or https:// URL that names a host")
        return url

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
        """Where the API reads the provider's discovery document."""
        return self.discovery_url or (
            f"{self.issuer.rstrip('/')}/.well-known/openid-configuration"
        )


class ProcessSettings(BaseSettings):
    """The variables of one process. Each is named ``PORTLED_<FIELD>``, and a group
    adds ``__<FIELD>``: ``PORTLED_DATABASE__PASSWORD``.

    A setting without a default must be given. A process that lacks one stops at
    start. A setting given empty counts as not given.

    A required group is written ``Field(default=...)``. Pydantic reads that as "no
    default". Type checkers read it as a default, so ``ApiSettings()`` takes no
    arguments: the environment supplies them.
    """

    model_config = SettingsConfigDict(
        env_prefix="PORTLED_",
        env_nested_delimiter="__",
        env_ignore_empty=True,
        hide_input_in_errors=True,
    )


class MigrationSettings(ProcessSettings):
    """The ``migrate`` service and ``users list``, which sign in as
    ``portled_migrator``."""

    database: DatabaseSettings = Field(default=...)


class CliSettings(ProcessSettings):
    """``users disable`` and ``users link``, which sign in as ``portled_api``.
    They name an identity of the API's identity provider."""

    database: DatabaseSettings = Field(default=...)
    oidc: OidcSettings = Field(default=...)


class ApiSettings(ProcessSettings):
    """The ``api`` service, which signs in as ``portled_api``."""

    database: DatabaseSettings = Field(default=...)
    oidc: OidcSettings = Field(default=...)
    # A loopback http:// URL turns on local HTTP mode.
    public_url: str = "http://127.0.0.1:8000"
    max_upload_bytes: int = 26_214_400

    @field_validator("public_url")
    @classmethod
    def _https_or_loopback_http(cls, public_url: str) -> str:
        """Plain HTTP is allowed only on loopback, so access tokens never travel
        unencrypted over a network. No trailing slash: the realm import and
        /docs both append ``/docs/oauth2-redirect``, and Keycloak matches the
        callback exactly, so a slash would make them disagree."""
        if public_url.endswith("/"):
            raise ValueError("must not end with a slash")
        return https_or_loopback_http(public_url)

    @field_validator("public_url")
    @classmethod
    def _path_is_a_plain_prefix(cls, public_url: str) -> str:
        """The path goes, as it is, into the OpenAPI document's server and the
        documentation's callback. So it can't be one that names another host,
        as ``//elsewhere.example`` would, or that holds a query or a fragment."""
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

    @property
    def local_http_mode(self) -> bool:
        """Whether the API is served over plain HTTP on loopback."""
        return urlsplit(self.public_url).scheme == "http"

    @property
    def public_path(self) -> str:
        """The path prefix a proxy serves the API under, such as ``/ledger``, or
        empty when it is served at the root."""
        return urlsplit(self.public_url).path


class WorkerSettings(ProcessSettings):
    """The ``worker`` service, which signs in as ``portled_worker``."""

    # The provider's own variable, without the prefix. Only cloud processing
    # needs it (docs/operations.md#model-selection).
    anthropic_api_key: SecretStr | None = Field(
        default=None, validation_alias="ANTHROPIC_API_KEY"
    )

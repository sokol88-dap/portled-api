"""Settings read from the environment (docs/operations.md#environment-variables).

Each process has its own settings class, made of groups such as
``DatabaseSettings``. A process reads only its own class, so it never sees the
settings of another process. A class has a field only while code uses it by name.

Two or more settings of one concern form a group, and a setting with no siblings
stays a flat field (docs/decisions/0016-settings-groups.md).
"""

from typing import Self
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

# The host names local HTTP mode serves (docs/security.md#sessions-and-cookies).
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class DatabaseSettings(BaseModel):
    """The PostgreSQL database, and the role this process signs in as.

    Every process reads the same variables, and each one is given the user and
    password of its own role (docs/data-model.md#roles-bootstrap-and-grants).
    """

    # A validation error would otherwise quote the values it was given,
    # the password among them.
    model_config = ConfigDict(hide_input_in_errors=True)

    host: str = "db"
    port: int = 5432
    name: str = "portled"
    user: str
    password: SecretStr


class SessionSettings(BaseModel):
    """How long a browser session lasts (docs/security.md#sessions-and-cookies).
    Zero or less would end every session at once."""

    ttl_seconds: PositiveInt = 28_800
    idle_seconds: PositiveInt = 1_800


class LoginThrottleSettings(BaseModel):
    """Failed sign-ins allowed per key in each fixed window
    (docs/security.md#rate-limiting). Zero or less would turn a limit off."""

    max_failures_per_login: PositiveInt = 5
    max_failures_per_ip: PositiveInt = 30
    window_seconds: PositiveInt = 900


class TokenSettings(BaseModel):
    """How long a personal API token may last, in days
    (docs/security.md#personal-api-tokens). A default beyond the maximum would
    issue tokens that the maximum forbids."""

    default_ttl_days: PositiveInt = 90
    max_ttl_days: PositiveInt = 365

    @model_validator(mode="after")
    def _default_within_the_maximum(self) -> Self:
        if self.default_ttl_days > self.max_ttl_days:
            raise ValueError("default_ttl_days must not exceed max_ttl_days")
        return self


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
    """``users create`` and ``users disable``, which sign in as ``portled_api``.
    They need only the database, never the API's secret key."""

    database: DatabaseSettings = Field(default=...)


class ApiSettings(ProcessSettings):
    """The ``api`` service, which signs in as ``portled_api``."""

    database: DatabaseSettings = Field(default=...)
    session: SessionSettings = Field(default_factory=SessionSettings)
    login_throttle: LoginThrottleSettings = Field(default_factory=LoginThrottleSettings)
    token: TokenSettings = Field(default_factory=TokenSettings)
    # Keys the CSRF tokens and the sign-in limit's digests. A short key could
    # be guessed.
    secret_key: SecretStr = Field(default=..., min_length=32)
    # A loopback http:// URL turns on local HTTP mode.
    public_url: str = "http://127.0.0.1:8000"
    # The proxies whose X-Forwarded-For names the client, comma-separated
    # addresses or networks (docs/security.md#rate-limiting).
    trusted_proxies: str = ""
    max_upload_bytes: int = 26_214_400

    @field_validator("public_url")
    @classmethod
    def _https_or_loopback_http(cls, public_url: str) -> str:
        """Plain HTTP is allowed only on loopback, so session cookies never travel
        unencrypted over a network. The URL must name a host, and a port only if
        it is a valid one."""
        url = urlsplit(public_url)
        try:
            # Reading the port checks it: a port that isn't a number from 0 to
            # 65535 raises ValueError.
            _ = url.port
        except ValueError:
            raise ValueError("has a port that isn't valid") from None
        if not url.hostname:
            raise ValueError("must name a host")
        if url.scheme == "https" or (
            url.scheme == "http" and url.hostname in LOOPBACK_HOSTS
        ):
            return public_url
        raise ValueError("must be an https:// URL, or http:// on a loopback address")

    @property
    def local_http_mode(self) -> bool:
        """Whether the API is served over plain HTTP on loopback."""
        return urlsplit(self.public_url).scheme == "http"


class WorkerSettings(ProcessSettings):
    """The ``worker`` service, which signs in as ``portled_worker``."""

    # The provider's own variable, without the prefix. Only cloud processing
    # needs it (docs/operations.md#model-selection).
    anthropic_api_key: SecretStr | None = Field(
        default=None, validation_alias="ANTHROPIC_API_KEY"
    )

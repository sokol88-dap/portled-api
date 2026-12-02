"""Settings read from the environment (docs/operations.md#environment-variables).

Each process has its own settings class, made of groups such as
``DatabaseSettings``. A process reads only its own class, so it never sees the
settings of another process. A class has a field only while code uses it by name.
"""

from pydantic import BaseModel, ConfigDict, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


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


class ApiSettings(ProcessSettings):
    """The ``api`` service, ``users create`` and ``users disable``, which sign in
    as ``portled_api``."""

    database: DatabaseSettings = Field(default=...)
    max_upload_bytes: int = 26_214_400


class WorkerSettings(ProcessSettings):
    """The ``worker`` service, which signs in as ``portled_worker``."""

    # The provider's own variable, without the prefix. Only cloud processing
    # needs it (docs/operations.md#model-selection).
    anthropic_api_key: SecretStr | None = Field(
        default=None, validation_alias="ANTHROPIC_API_KEY"
    )

"""Settings read from the environment (docs/operations.md#environment-variables)."""

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Variables from docs/operations.md#environment-variables, with the same names
    and defaults. A field exists only while code uses it by name.

    A secret has no default. Each process receives only the secrets it needs, so a
    secret that was not given (or was given empty) is ``None``, and the code that
    uses it fails then.
    """

    model_config = SettingsConfigDict(env_prefix="PORTLED_", env_ignore_empty=True)

    max_upload_bytes: int = 26_214_400
    migration_database_url: SecretStr | None = None
    anthropic_api_key: SecretStr | None = Field(
        default=None, validation_alias="ANTHROPIC_API_KEY"
    )

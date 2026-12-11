"""Application configuration loaded from environment variables."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings for the double-entry ledger service."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = Field(default="double-entry-ledger")
    app_env: str = Field(default="development")
    log_level: str = Field(default="INFO")

    database_url: str = Field(default="", repr=False)
    migration_database_url: str = Field(default="", repr=False)
    api_keys: str = Field(default="", repr=False)
    api_key_min_length: int = Field(default=32, ge=32, le=128)
    api_key_max_length: int = Field(default=128, ge=32, le=128)
    rate_limit_requests: int = Field(default=100, ge=1)
    rate_limit_window_seconds: int = Field(default=60, ge=1)
    max_request_body_bytes: int = Field(default=65_536, ge=1, le=1_048_576)
    max_transaction_amount_minor: int = Field(
        default=1_000_000_000_000, ge=1, le=9_223_372_036_854_775_807
    )
    max_account_name_length: int = Field(default=120, ge=1, le=255)
    max_description_length: int = Field(default=500, ge=1, le=2_000)
    max_page_size: int = Field(default=100, ge=1, le=1_000)
    db_pool_min_size: int = Field(default=2, ge=1)
    db_pool_max_size: int = Field(default=10, ge=1)
    db_pool_timeout_seconds: float = Field(default=5.0, gt=0.0)
    db_lock_timeout_ms: int = Field(default=2_000, ge=1)
    db_statement_timeout_ms: int = Field(default=10_000, ge=1)
    app_shutdown_timeout_seconds: float = Field(default=10.0, gt=0.0)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()

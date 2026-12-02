from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration loaded from environment and .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        populate_by_name=True,
    )

    edgar_user_agent: str = Field(min_length=1)
    # Disk cache for raw SEC responses. Unset, this stays `.edgar_cache`
    # (unchanged). `EDGAR_CACHE_DIR` is the documented name and wins when
    # both are set. `TICKERLENS_EDGAR_CACHE_DIR` is accepted as an alias.
    # Nothing in the entrypoint sets either variable.
    edgar_cache_dir: Path = Field(
        default=Path(".edgar_cache"),
        validation_alias=AliasChoices(
            "EDGAR_CACHE_DIR",
            "TICKERLENS_EDGAR_CACHE_DIR",
        ),
    )
    database_url: str = "sqlite:///tickerlens.db"
    # Shared passcode gate for the publicly hosted site (Railway). When set,
    # every route except /login, /logout, /healthz and /static/* requires the
    # passcode (see tickerlens.auth). When unset (local dev) the gate is
    # inactive and the site stays open.
    tickerlens_passcode: str | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()

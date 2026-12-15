"""Configuration loading from .env and runtime overrides."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    vault_root: Path | None = Field(default=None, validation_alias="VAULT_ROOT")
    user_agent: str = Field(
        default=(
            "obsidian-vault/0.1.0 (https://github.com/Brenex/obsidian-vault; contact@example.com)"
        ),
        validation_alias="USER_AGENT",
    )

    # Books
    google_books_api_key: str = Field(default="", validation_alias="GOOGLE_BOOKS_API_KEY")

    # Music
    discogs_token: str = Field(default="", validation_alias="DISCOGS_TOKEN")

    # Video games
    scandex_api_token: str = Field(default="", validation_alias="SCANDEX_API_TOKEN")
    twitch_client_id: str = Field(default="", validation_alias="TWITCH_CLIENT_ID")
    twitch_client_secret: str = Field(default="", validation_alias="TWITCH_CLIENT_SECRET")
    rawg_api_key: str = Field(default="", validation_alias="RAWG_API_KEY")
    thegamesdb_api_key: str = Field(default="", validation_alias="THEGAMESDB_API_KEY")
    steamgriddb_api_key: str = Field(default="", validation_alias="STEAMGRIDDB_API_KEY")
    mobygames_api_key: str = Field(default="", validation_alias="MOBYGAMES_API_KEY")
    game_cover_priority: str = Field(
        default="igdb",
        validation_alias="GAME_COVER_PRIORITY",
    )

    # Movies & UPC lookup
    tmdb_read_access_token: str = Field(default="", validation_alias="TMDB_READ_ACCESS_TOKEN")
    tmdb_api_key: str = Field(default="", validation_alias="TMDB_API_KEY")
    upcitemdb_user_key: str = Field(default="", validation_alias="UPCITEMDB_USER_KEY")
    upcitemdb_key_type: str = Field(default="3scale", validation_alias="UPCITEMDB_KEY_TYPE")

    # Pipeline tuning
    watch_debounce_seconds: float = Field(default=2.0, validation_alias="WATCH_DEBOUNCE_SECONDS")
    watch_poll_interval_seconds: float = Field(
        default=15.0, validation_alias="WATCH_POLL_INTERVAL_SECONDS"
    )
    max_genres: int = Field(default=5, validation_alias="MAX_GENRES")
    http_timeout_seconds: float = Field(default=15.0, validation_alias="HTTP_TIMEOUT_SECONDS")
    state_dir: Path = Field(
        default=Path("~/.cache/obsidian-vault"),
        validation_alias="OBSIDIAN_VAULT_STATE_DIR",
    )

    @field_validator("vault_root", mode="before")
    @classmethod
    def _expand_optional_path(cls, value: str | Path | None) -> Path | None:
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        return Path(text).expanduser()

    @field_validator("state_dir", mode="before")
    @classmethod
    def _expand_state_dir(cls, value: str | Path) -> Path:
        return Path(str(value).strip() or "~/.cache/obsidian-vault").expanduser()

    def require_vault_root(self, override: Path | None = None) -> Path:
        """Return resolved vault path or raise a clear configuration error."""
        target = override.expanduser() if override is not None else self.vault_root
        if target is None:
            raise ValueError(
                "VAULT_ROOT is not configured. Set VAULT_ROOT in .env or pass --vault."
            )
        return target.resolve()


def load_settings(
    env_file: Path | None = None,
    vault_override: Path | None = None,
) -> Settings:
    """Load settings from the specified .env file (or default .env) with optional vault override."""
    settings = Settings(_env_file=env_file) if env_file is not None else Settings()
    if vault_override is not None:
        settings = settings.model_copy(update={"vault_root": vault_override.expanduser()})
    return settings

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "Telegram Sales Bot"
    app_env: str = "development"
    app_secret: str = Field(default="development-only-secret-change-me", min_length=16)
    database_url: str = "postgresql+asyncpg://bot:bot@localhost:5432/bot"
    telegram_bot_token: str = ""
    public_base_url: str = ""
    healthchecks_ping_url: str = ""
    healthchecks_interval_seconds: int = Field(default=60, ge=30, le=3600)
    admin_username: str = "owner"
    admin_password: str = "change-me-now"

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"

    def validate_production_secrets(self) -> None:
        if not self.is_production:
            return
        unsafe = {
            "development-only-secret-change-me",
            "change-me-now",
        }
        if self.app_secret in unsafe or self.admin_password in unsafe:
            raise RuntimeError("Production secrets must be changed")


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    settings.validate_production_secrets()
    return settings

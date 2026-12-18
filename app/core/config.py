"""Application settings, loaded from environment variables (and backend/.env locally).

Secrets are never logged: `Settings.__repr__` hides them and `safe_summary()` is the only
thing the app prints about its configuration.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=True
    )

    APP_ENV: str = "development"  # production | development | test
    APP_BASE_URL: str = "http://localhost:5173"

    # Database (TiDB Cloud). DATABASE_URL overrides the parts (used by tests: sqlite).
    DATABASE_URL: str | None = None
    DB_HOST: str = "localhost"
    DB_PORT: int = 4000
    DB_USERNAME: str = ""
    DB_PASSWORD: SecretStr = SecretStr("")
    DB_DATABASE: str = "laksh-stage"
    DB_POOL_SIZE: int = 3
    DB_MAX_OVERFLOW: int = 2
    DB_POOL_RECYCLE: int = 240

    # Storage (Supabase Storage, files only)
    STORAGE_PROVIDER: str = "supabase"  # supabase | memory
    SUPABASE_URL: str = ""
    SUPABASE_SECRET_KEY: SecretStr = SecretStr("")
    SUPABASE_BUCKET: str = "project-documents"
    STORAGE_QUOTA_BYTES: int = 1024 * 1024 * 1024
    SIGNED_URL_TTL_SECONDS: int = 300
    MAX_EXCEL_BYTES: int = 5 * 1024 * 1024
    MAX_IMAGE_BYTES: int = 20 * 1024 * 1024
    MAX_BODY_BYTES: int = 21 * 1024 * 1024

    SESSION_IDLE_HOURS: int = 12
    SESSION_MAX_DAYS: int = 7
    DISPLAY_TZ: str = "Asia/Kolkata"
    LOG_LEVEL: str = "INFO"
    STATIC_DIR: str = str(BACKEND_DIR / "app" / "static")

    LOGIN_RATE: str = "10/minute"
    WRITE_RATE: str = "120/minute"
    UPLOAD_RATE: str = "10/minute"
    RATE_LIMIT_ENABLED: bool = True

    @property
    def is_production(self) -> bool:
        return self.APP_ENV == "production"

    @property
    def cookie_prefix(self) -> str:
        return "__Host-" if self.is_production else ""

    @property
    def session_cookie(self) -> str:
        return f"{self.cookie_prefix}laksh_session"

    @property
    def csrf_cookie(self) -> str:
        return f"{self.cookie_prefix}laksh_csrf"

    def safe_summary(self) -> dict:
        return {
            "env": self.APP_ENV,
            "db_host": self.DB_HOST if not self.DATABASE_URL else "(DATABASE_URL)",
            "db_port": self.DB_PORT,
            "db_name": self.DB_DATABASE,
            "storage": self.STORAGE_PROVIDER,
            "bucket": self.SUPABASE_BUCKET,
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()

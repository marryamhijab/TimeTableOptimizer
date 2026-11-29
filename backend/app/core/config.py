"""Validated application settings loaded from environment and backend .env."""

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Runtime configuration for the API and MongoDB connection."""

    app_name: str = "TimeTableOptimizer API"
    app_version: str = "1.0.0"
    environment: str = "development"
    debug: bool = False
    api_v1_prefix: str = "/api/v1"
    database_url: str = "mongodb://localhost:27017"
    database_name: str = "timetable_optimizer"
    cors_origins: list[str] = [
        "http://localhost:3000",
        "http://localhost:5173",
    ]
    log_level: str = "INFO"
    allocation_upload_max_bytes: int = Field(
        default=10 * 1024 * 1024,
        gt=0,
        le=50 * 1024 * 1024,
    )
    allocation_upload_storage_directory: Path = (
        BACKEND_ROOT / "storage" / "allocation-imports"
    )

    model_config = SettingsConfigDict(
        env_file=BACKEND_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )


@lru_cache
def get_settings() -> Settings:
    """Return one cached settings instance for the running process."""
    return Settings()

"""Configuration loading tests."""

from app.core.config import Settings


def test_settings_load_environment_overrides(monkeypatch) -> None:
    monkeypatch.setenv("APP_NAME", "Test API")
    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.setenv("DATABASE_NAME", "test_database")
    monkeypatch.setenv("CORS_ORIGINS", '["http://test.example"]')

    settings = Settings(_env_file=None)

    assert settings.app_name == "Test API"
    assert settings.debug is True
    assert settings.database_name == "test_database"
    assert settings.cors_origins == ["http://test.example"]


def test_settings_have_safe_development_defaults() -> None:
    settings = Settings(_env_file=None)

    assert settings.database_url == "mongodb://localhost:27017"
    assert settings.database_name == "timetable_optimizer"
    assert settings.api_v1_prefix == "/api/v1"

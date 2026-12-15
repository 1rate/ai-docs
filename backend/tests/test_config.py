import pytest
from app.core.config import DEFAULT_JWT_SECRET, Settings, validate_production_settings


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_production_rejects_default_jwt_secret() -> None:
    with pytest.raises(RuntimeError):
        validate_production_settings(
            _settings(app_env="production", jwt_secret_key=DEFAULT_JWT_SECRET)
        )


def test_production_rejects_short_jwt_secret() -> None:
    with pytest.raises(RuntimeError):
        validate_production_settings(_settings(app_env="production", jwt_secret_key="x" * 31))


def test_production_requires_secure_cookies() -> None:
    with pytest.raises(RuntimeError):
        validate_production_settings(
            _settings(app_env="production", jwt_secret_key="x" * 32, cookie_secure=False)
        )


def test_production_accepts_strong_jwt_secret() -> None:
    validate_production_settings(_settings(app_env="production", jwt_secret_key="x" * 32))


def test_dev_allows_default_jwt_secret() -> None:
    validate_production_settings(_settings(app_env="dev", jwt_secret_key=DEFAULT_JWT_SECRET))

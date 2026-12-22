import pytest
from app.schemas.auth import LoginRequest, RegisterRequest, TokenResponse
from pydantic import ValidationError


def _payload(password: str) -> dict:
    return {
        "email": "user@example.com",
        "first_name": "Ada",
        "last_name": "Lovelace",
        "password": password,
    }


def test_register_accepts_72_byte_password() -> None:
    RegisterRequest(**_payload("a" * 72))


def test_register_rejects_password_over_72_bytes() -> None:
    with pytest.raises(ValidationError):
        RegisterRequest(**_payload("a" * 73))


def test_register_counts_utf8_bytes_not_characters() -> None:
    # 40 Cyrillic characters encode to 80 bytes.
    with pytest.raises(ValidationError):
        RegisterRequest(**_payload("ы" * 40))


def test_register_keeps_minimum_length() -> None:
    with pytest.raises(ValidationError):
        RegisterRequest(**_payload("short"))


def test_login_accepts_72_byte_password() -> None:
    LoginRequest(email="user@example.com", password="a" * 72)


def test_login_rejects_password_over_72_bytes() -> None:
    with pytest.raises(ValidationError):
        LoginRequest(email="user@example.com", password="a" * 73)


def test_login_counts_utf8_bytes_not_characters() -> None:
    # 40 Cyrillic characters encode to 80 bytes.
    with pytest.raises(ValidationError):
        LoginRequest(email="user@example.com", password="ы" * 40)


def test_token_response_keeps_refresh_token_cookie_only() -> None:
    assert "refresh_token" not in TokenResponse.model_fields

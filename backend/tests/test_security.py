import uuid
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from app.core.config import settings
from app.core.security import (
    create_access_token,
    decode_access_token,
    hash_password,
    password_length_error,
    password_within_bcrypt_limit,
    verify_password,
)


def test_password_hash_roundtrip() -> None:
    hashed = hash_password("secret12345")
    assert hashed != "secret12345"
    assert verify_password("secret12345", hashed)
    assert not verify_password("wrong", hashed)


def test_password_length_error_messages() -> None:
    assert password_length_error("a" * 7) == "Password must be at least 8 UTF-8 bytes"
    assert password_length_error("a" * 8) is None
    assert password_length_error("a" * 72) is None
    assert password_length_error("a" * 73) == "Password must be at most 72 bytes"
    assert password_length_error("ы" * 40) == "Password must be at most 72 bytes"


def test_password_within_bcrypt_limit_matches_byte_count() -> None:
    assert password_within_bcrypt_limit("a" * 72) is True
    assert password_within_bcrypt_limit("a" * 73) is False
    assert password_within_bcrypt_limit("ы" * 40) is False


@pytest.mark.parametrize(
    "corrupt_hash",
    ["not-a-bcrypt-hash", "", "$2b$12$short", "foreign$2b$12$xxxxxxxxxxxxxxxxxxxxxx"],
)
def test_verify_password_rejects_corrupt_hash_without_raising(corrupt_hash: str) -> None:
    # A3: a corrupt/foreign hash in the DB is an auth failure, not a 500.
    assert verify_password("secret12345", corrupt_hash) is False


def test_access_token_contains_claims() -> None:
    token, jti, _expires = create_access_token(
        subject="00000000-0000-0000-0000-000000000001",
        role="admin",
    )
    payload = decode_access_token(token)
    assert payload["sub"] == "00000000-0000-0000-0000-000000000001"
    assert payload["role"] == "admin"
    assert payload["type"] == "access"
    assert payload["jti"] == jti


def test_access_token_jti_unique_and_exp_about_15_minutes() -> None:
    subject = str(uuid.uuid4())
    before = datetime.now(timezone.utc)
    token1, jti1, exp1 = create_access_token(subject=subject, role="user")
    token2, jti2, exp2 = create_access_token(subject=subject, role="user")
    after = datetime.now(timezone.utc)

    assert jti1 != jti2
    assert token1 != token2
    # Contract pinned at 15 minutes, not derived from settings (review nit):
    # changing the default must fail here consciously.
    expected = timedelta(minutes=15)
    assert settings.access_token_expire_minutes == 15
    assert (
        before + expected - timedelta(seconds=2) <= exp1 <= after + expected + timedelta(seconds=2)
    )
    assert decode_access_token(token1)["exp"] == int(exp1.timestamp())
    assert exp2 > before


def _craft_token(payload: dict, secret: str, **encode_kwargs) -> str:
    return jwt.encode(
        payload, secret, algorithm=encode_kwargs.pop("algorithm", "HS256"), **encode_kwargs
    )


def test_token_signed_with_wrong_secret_is_rejected() -> None:
    subject = str(uuid.uuid4())
    future = datetime.now(timezone.utc) + timedelta(minutes=5)
    token = _craft_token(
        {"sub": subject, "role": "user", "type": "access", "jti": str(uuid.uuid4()), "exp": future},
        secret="attacker-controlled-secret-32-chars",
    )
    with pytest.raises(jwt.InvalidTokenError):
        decode_access_token(token)


def test_token_with_tampered_signature_is_rejected() -> None:
    token, _, _ = create_access_token(subject=str(uuid.uuid4()), role="user")
    head, payload, signature = token.split(".")
    tampered = f"{head}.{payload}.{'A' if signature[0] != 'A' else 'B'}{signature[1:]}"
    with pytest.raises(jwt.InvalidTokenError):
        decode_access_token(tampered)


def test_token_with_alg_none_is_rejected() -> None:
    future = datetime.now(timezone.utc) + timedelta(minutes=5)
    token = _craft_token(
        {
            "sub": str(uuid.uuid4()),
            "role": "admin",
            "type": "access",
            "jti": str(uuid.uuid4()),
            "exp": future,
        },
        secret="",
        algorithm="none",
    )
    with pytest.raises(jwt.InvalidTokenError):
        decode_access_token(token)


def test_expired_access_token_is_rejected() -> None:
    token, _, _ = create_access_token(
        subject=str(uuid.uuid4()), role="user", expires_delta=timedelta(seconds=-60)
    )
    with pytest.raises(jwt.InvalidTokenError):
        decode_access_token(token)


def test_refresh_type_token_is_not_an_access_token() -> None:
    future = datetime.now(timezone.utc) + timedelta(minutes=5)
    token = _craft_token(
        {
            "sub": str(uuid.uuid4()),
            "role": "user",
            "type": "refresh",
            "jti": str(uuid.uuid4()),
            "exp": future,
        },
        secret=settings.jwt_secret_key,
    )
    with pytest.raises(jwt.InvalidTokenError):
        decode_access_token(token)

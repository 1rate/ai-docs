import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.api.v1 import auth
from app.core.config import settings
from app.core.security import (
    DUMMY_PASSWORD_HASH,
    decode_access_token,
    hash_password,
    hash_token,
    verify_password,
)
from app.db.session import get_db
from app.main import app
from app.models.enums import UserRole
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.schemas.auth import LoginRequest, RegisterRequest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from starlette.responses import Response

from tests.conftest import StatementSession


class FakeDb(StatementSession):
    def __init__(self) -> None:
        super().__init__({})


class UserDb:
    """Statement-interpreting fake over a real User row (review finding):
    the email WHERE clause is really evaluated, so mixed-case tests fail if
    production drops `.lower()` from the lookup."""

    def __init__(self, user, *, fail_commit=False):
        self.user = user
        self.fail_commit = fail_commit
        self.rolled_back = False
        self._session = StatementSession({User: [user]} if user is not None else {})

    @property
    def added(self):
        return self._session.added

    async def execute(self, statement):
        return await self._session.execute(statement)

    def add(self, instance) -> None:
        self._session.add(instance)

    async def commit(self) -> None:
        if self.fail_commit:
            raise IntegrityError("INSERT INTO users", {}, Exception("duplicate key"))
        await self._session.commit()

    async def rollback(self) -> None:
        self.rolled_back = True
        await self._session.rollback()

    async def refresh(self, _instance) -> None:
        return None


def _existing_user(email="user@example.com", password="correct-password", **overrides):
    base = {
        "id": uuid.uuid4(),
        "email": email,
        "hashed_password": hash_password(password),
        "is_active": True,
        "role": UserRole.user,
        "last_login_at": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _cookie_value(response: Response, name: str) -> str:
    headers = response.headers.getlist("set-cookie")
    header = next((h for h in headers if h.startswith(f"{name}=")), None)
    assert header is not None, headers
    return header.split("=", 1)[1].split(";", 1)[0]


async def test_login_unknown_email_returns_401(monkeypatch) -> None:
    calls: list[str] = []

    def counting_verify(password: str, hashed_password: str) -> bool:
        calls.append(hashed_password)
        return verify_password(password, hashed_password)

    monkeypatch.setattr(auth, "verify_password", counting_verify)

    with pytest.raises(HTTPException) as exc_info:
        await auth.login(
            LoginRequest(email="missing@example.com", password="guess-guess"),
            Response(),
            db=FakeDb(),
        )

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "Incorrect email or password"
    assert calls == [DUMMY_PASSWORD_HASH]


async def test_login_unknown_email_still_issues_no_tokens(monkeypatch) -> None:
    issue = AsyncMock()
    monkeypatch.setattr(auth, "issue_tokens", issue)

    with pytest.raises(HTTPException):
        await auth.login(
            LoginRequest(email="missing@example.com", password="guess-guess"),
            Response(),
            db=FakeDb(),
        )

    issue.assert_not_awaited()


@pytest.mark.asyncio
async def test_login_wrong_password_existing_user_401_no_tokens(monkeypatch) -> None:
    issue = AsyncMock()
    monkeypatch.setattr(auth, "issue_tokens", issue)
    user = _existing_user()

    with pytest.raises(HTTPException) as exc_info:
        await auth.login(
            LoginRequest(email="user@example.com", password="wrong-password"),
            Response(),
            db=UserDb(user),
        )

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "Incorrect email or password"
    issue.assert_not_awaited()


@pytest.mark.asyncio
async def test_login_inactive_user_rejected_no_tokens(monkeypatch) -> None:
    issue = AsyncMock()
    monkeypatch.setattr(auth, "issue_tokens", issue)
    user = _existing_user(is_active=False)

    with pytest.raises(HTTPException) as exc_info:
        await auth.login(
            LoginRequest(email="user@example.com", password="correct-password"),
            Response(),
            db=UserDb(user),
        )

    assert exc_info.value.status_code == 403
    issue.assert_not_awaited()


@pytest.mark.asyncio
async def test_login_corrupt_stored_hash_is_401_not_500(monkeypatch) -> None:
    issue = AsyncMock()
    monkeypatch.setattr(auth, "issue_tokens", issue)
    user = _existing_user(hashed_password="garbage-hash")

    with pytest.raises(HTTPException) as exc_info:
        await auth.login(
            LoginRequest(email="USER@example.com", password="correct-password"),
            Response(),
            db=UserDb(user),
        )

    assert exc_info.value.status_code == 401
    issue.assert_not_awaited()


@pytest.mark.asyncio
async def test_login_success_is_case_insensitive_and_sets_session_cookies() -> None:
    user = _existing_user(email="user@example.com")
    db = UserDb(user)
    response = Response()

    result = await auth.login(
        LoginRequest(email="USER@Example.COM", password="correct-password"),
        response,
        db=db,
    )

    access_cookie = _cookie_value(response, settings.access_cookie_name)
    refresh_cookie = _cookie_value(response, settings.refresh_cookie_name)
    assert result.access_token == access_cookie
    payload = decode_access_token(access_cookie)
    assert payload["sub"] == str(user.id)
    assert payload["role"] == UserRole.user.value
    assert user.last_login_at is not None
    (stored,) = db.added
    assert isinstance(stored, RefreshToken)
    assert stored.user_id == user.id
    assert stored.token_hash == hash_token(refresh_cookie)
    assert stored.token_hash != refresh_cookie


@pytest.mark.asyncio
async def test_register_persists_normalized_user_with_hashed_password() -> None:
    db = UserDb(None)

    result = await auth.register(
        RegisterRequest(
            email="Ada@Example.COM",
            first_name="  Ada  ",
            last_name="  Lovelace  ",
            password="correct-password",
        ),
        db=db,
    )

    assert result.email == "ada@example.com"
    assert result.first_name == "Ada"
    assert result.last_name == "Lovelace"
    assert result.role == UserRole.user
    assert result.hashed_password != "correct-password"
    assert verify_password("correct-password", result.hashed_password)
    assert db.added == [result]


@pytest.mark.asyncio
async def test_register_duplicate_email_is_409(monkeypatch) -> None:
    db = UserDb(_existing_user())

    with pytest.raises(HTTPException) as exc_info:
        await auth.register(
            RegisterRequest(
                email="User@Example.COM",
                first_name="Ada",
                last_name="Lovelace",
                password="password-123",
            ),
            db=db,
        )

    assert exc_info.value.status_code == 409
    assert db.added == []


@pytest.mark.asyncio
async def test_register_race_unique_violation_is_409_not_500() -> None:
    db = UserDb(None, fail_commit=True)

    with pytest.raises(HTTPException) as exc_info:
        await auth.register(
            RegisterRequest(
                email="user@example.com",
                first_name="Ada",
                last_name="Lovelace",
                password="password-123",
            ),
            db=db,
        )

    assert exc_info.value.status_code == 409
    assert db.rolled_back
    assert db.added[0].email == "user@example.com"


def test_refresh_endpoint_maps_value_error_to_401_and_clears_cookies_on_wire(monkeypatch) -> None:
    # Wire-level (review finding): cookies cleared on the injected Response
    # are dropped when the endpoint raises, so this must go through routing.
    async def broken_rotate(db, *, raw_refresh_token: str):
        raise ValueError("Refresh token revoked")

    monkeypatch.setattr(auth, "rotate_refresh_token", broken_rotate)

    async def fake_db():
        yield FakeDb()

    async def no_limit():
        return None

    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[auth._refresh_limit] = no_limit
    try:
        response = TestClient(app, raise_server_exceptions=False).post(
            "/api/v1/auth/refresh",
            cookies={settings.refresh_cookie_name: "raw-token"},
        )
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(auth._refresh_limit, None)

    assert response.status_code == 401
    assert response.json()["detail"] == "Refresh token revoked"
    cookies = response.headers.get_list("set-cookie")
    assert any(f"{settings.access_cookie_name}=" in c and "Max-Age=0" in c for c in cookies), (
        cookies
    )
    assert any(f"{settings.refresh_cookie_name}=" in c and "Max-Age=0" in c for c in cookies), (
        cookies
    )


def test_refresh_without_cookie_is_401_and_clears_cookies_on_wire() -> None:
    async def fake_db():
        yield FakeDb()

    async def no_limit():
        return None

    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[auth._refresh_limit] = no_limit
    try:
        response = TestClient(app, raise_server_exceptions=False).post("/api/v1/auth/refresh")
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(auth._refresh_limit, None)
    assert response.status_code == 401
    assert response.json()["detail"] == "Refresh token missing"
    cookies = response.headers.get_list("set-cookie")
    assert any(f"{settings.access_cookie_name}=" in c and "Max-Age=0" in c for c in cookies)
    assert any(f"{settings.refresh_cookie_name}=" in c and "Max-Age=0" in c for c in cookies)

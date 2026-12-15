import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.api.v1 import auth
from app.core.security import DUMMY_PASSWORD_HASH, hash_password, verify_password
from app.models.enums import UserRole
from app.schemas.auth import LoginRequest, RegisterRequest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from starlette.responses import Response


class EmptyUserResult:
    def scalar_one_or_none(self):
        return None


class FakeDb:
    async def execute(self, *_args, **_kwargs):
        return EmptyUserResult()


class UserDb:
    """Returns one preset user for the email SELECT; records added users."""

    def __init__(self, user, *, fail_commit=False):
        self.user = user
        self.fail_commit = fail_commit
        self.added = []
        self.rolled_back = False

    async def execute(self, *_args, **_kwargs):
        preset = self.user

        class Result:
            def scalar_one_or_none(self):
                return preset

        return Result()

    def add(self, instance) -> None:
        self.added.append(instance)

    async def commit(self) -> None:
        if self.fail_commit:
            raise IntegrityError("INSERT INTO users", {}, Exception("duplicate key"))

    async def rollback(self) -> None:
        self.rolled_back = True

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


@pytest.mark.asyncio
async def test_refresh_endpoint_maps_value_error_to_401_and_clears_cookies(monkeypatch) -> None:
    from starlette.requests import Request

    async def broken_rotate(db, *, raw_refresh_token: str):
        raise ValueError("Refresh token revoked")

    monkeypatch.setattr(auth, "rotate_refresh_token", broken_rotate)
    request = Request(
        {
            "type": "http",
            "headers": [(b"cookie", b"refresh_token=raw-token")],
            "client": ("10.0.0.5", 1234),
        }
    )
    response = Response()

    with pytest.raises(HTTPException) as exc_info:
        await auth.refresh(request, response, db=FakeDb())

    assert exc_info.value.status_code == 401
    cookies = response.headers.getlist("set-cookie")
    assert any("access_token=" in cookie and "Max-Age=0" in cookie for cookie in cookies)
    assert any("refresh_token=" in cookie and "Max-Age=0" in cookie for cookie in cookies)

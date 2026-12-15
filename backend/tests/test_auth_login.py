from unittest.mock import AsyncMock

import pytest
from app.api.v1 import auth
from app.core.security import DUMMY_PASSWORD_HASH, verify_password
from app.schemas.auth import LoginRequest
from fastapi import HTTPException
from starlette.responses import Response


class EmptyUserResult:
    def scalar_one_or_none(self):
        return None


class FakeDb:
    async def execute(self, *_args, **_kwargs):
        return EmptyUserResult()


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

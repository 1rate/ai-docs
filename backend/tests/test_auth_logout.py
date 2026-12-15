from unittest.mock import AsyncMock

from app.api.v1 import auth
from app.core.security import create_access_token, decode_access_token
from starlette.requests import Request
from starlette.responses import Response


class BrokenDb:
    async def execute(self, *_args, **_kwargs):
        raise ConnectionError("db down")


def _request(token: str) -> Request:
    cookie = f"access_token={token}; refresh_token=raw-refresh"
    return Request(
        {
            "type": "http",
            "headers": [(b"cookie", cookie.encode())],
            "client": ("10.0.0.5", 1234),
        }
    )


async def test_logout_survives_redis_and_db_failures(monkeypatch) -> None:
    token, _jti, _exp = create_access_token(subject="user-id", role="user")
    calls: list[str] = []

    def counting_decode(raw: str) -> dict:
        calls.append(raw)
        return decode_access_token(raw)

    async def broken_blacklist(**_kwargs) -> None:
        raise ConnectionError("redis down")

    monkeypatch.setattr(auth, "decode_access_token", counting_decode)
    monkeypatch.setattr(auth, "blacklist_access_token", broken_blacklist)

    response = Response()
    result = await auth.logout(_request(token), response, db=BrokenDb())

    assert result.detail == "Logged out"
    assert calls == [token]  # decoded once
    cookies = response.headers.getlist("set-cookie")
    assert any("access_token=" in cookie for cookie in cookies)
    assert any("refresh_token=" in cookie for cookie in cookies)


async def test_logout_revokes_refresh_token_when_available(monkeypatch) -> None:
    token, _jti, _exp = create_access_token(subject="user-id", role="user")
    revoke = AsyncMock()
    monkeypatch.setattr(auth, "blacklist_access_token", AsyncMock())
    monkeypatch.setattr(auth, "revoke_refresh_token", revoke)

    await auth.logout(_request(token), Response(), db=BrokenDb())

    revoke.assert_awaited_once()

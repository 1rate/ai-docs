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
    assert any("access_token=" in c and "Max-Age=0" in c for c in cookies)
    assert any("refresh_token=" in c and "Max-Age=0" in c for c in cookies)


async def test_logout_revokes_refresh_token_when_available(monkeypatch) -> None:
    token, _jti, _exp = create_access_token(subject="user-id", role="user")
    db = BrokenDb()
    revoke = AsyncMock()
    monkeypatch.setattr(auth, "blacklist_access_token", AsyncMock())
    monkeypatch.setattr(auth, "revoke_refresh_token", revoke)

    await auth.logout(_request(token), Response(), db=db)

    revoke.assert_awaited_once_with(db, "raw-refresh")


async def test_logout_blacklists_with_jti_and_expiry(monkeypatch) -> None:
    token, jti, exp = create_access_token(subject="user-id", role="user")
    seen: dict = {}

    async def capture_blacklist(*, jti: str, expires_at) -> None:
        seen["jti"] = jti
        seen["expires_at"] = expires_at

    monkeypatch.setattr(auth, "blacklist_access_token", capture_blacklist)
    monkeypatch.setattr(auth, "revoke_refresh_token", AsyncMock())

    await auth.logout(_request(token), Response(), db=BrokenDb())

    assert seen["jti"] == jti
    assert int(seen["expires_at"].timestamp()) == int(exp.timestamp())


async def test_logout_prefers_bearer_when_cookie_present(monkeypatch) -> None:
    cookie_token, cookie_jti, _ = create_access_token(subject="user-id", role="user")
    header_token, header_jti, _ = create_access_token(subject="user-id", role="user")
    seen: dict = {}

    async def capture_blacklist(*, jti: str, expires_at) -> None:
        seen["jti"] = jti

    monkeypatch.setattr(auth, "blacklist_access_token", capture_blacklist)
    monkeypatch.setattr(auth, "revoke_refresh_token", AsyncMock())

    request = Request(
        {
            "type": "http",
            "headers": [
                (b"cookie", f"access_token={cookie_token}; refresh_token=raw-refresh".encode()),
                (b"authorization", f"Bearer {header_token}".encode()),
            ],
            "client": ("10.0.0.5", 1234),
        }
    )

    await auth.logout(request, Response(), db=BrokenDb())

    assert seen["jti"] == header_jti
    assert seen["jti"] != cookie_jti


async def test_logout_with_garbage_access_token_still_clears_cookies(monkeypatch) -> None:
    blacklist = AsyncMock()
    monkeypatch.setattr(auth, "blacklist_access_token", blacklist)
    monkeypatch.setattr(auth, "revoke_refresh_token", AsyncMock())

    garbage_request = Request(
        {
            "type": "http",
            "headers": [(b"cookie", b"access_token=garbage; refresh_token=raw-refresh")],
            "client": ("10.0.0.5", 1234),
        }
    )
    response = Response()
    result = await auth.logout(garbage_request, response, db=BrokenDb())

    assert result.detail == "Logged out"
    blacklist.assert_not_awaited()
    cookies = response.headers.getlist("set-cookie")
    assert any("access_token=" in c and "Max-Age=0" in c for c in cookies), cookies
    assert any("refresh_token=" in c and "Max-Age=0" in c for c in cookies), cookies

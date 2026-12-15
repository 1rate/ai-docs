from typing import Optional
from unittest.mock import AsyncMock, patch

import pytest
from app.core.config import settings
from app.core.rate_limit import client_ip, enforce_rate_limit
from fastapi import HTTPException, Request


def _request(forwarded_for: Optional[str] = None) -> Request:
    headers = []
    if forwarded_for is not None:
        headers.append((b"x-forwarded-for", forwarded_for.encode()))
    scope = {"type": "http", "headers": headers, "client": ("10.0.0.5", 1234)}
    return Request(scope)


def test_client_ip_ignores_forwarded_header_by_default(monkeypatch) -> None:
    monkeypatch.setattr(settings, "trusted_proxy", False)
    assert client_ip(_request("203.0.113.7")) == "10.0.0.5"


def test_client_ip_uses_forwarded_header_behind_trusted_proxy(monkeypatch) -> None:
    monkeypatch.setattr(settings, "trusted_proxy", True)
    # The client controls the leading entries; only the proxy-appended last
    # entry is trustworthy, so rotating the header cannot bypass the limit.
    assert client_ip(_request("203.0.113.7, 198.51.100.9")) == "198.51.100.9"


@pytest.mark.asyncio
async def test_enforce_rate_limit_allows_within_window() -> None:
    redis = AsyncMock()
    redis.incr = AsyncMock(return_value=1)
    redis.expire = AsyncMock()
    with patch("app.core.rate_limit.get_redis", return_value=redis):
        await enforce_rate_limit(key="rate:test:1", limit=2, window_seconds=60)
    redis.incr.assert_awaited_once_with("rate:test:1")
    redis.expire.assert_awaited_once_with("rate:test:1", 60, nx=True)


@pytest.mark.asyncio
async def test_enforce_rate_limit_never_extends_existing_ttl() -> None:
    redis = AsyncMock()
    redis.incr = AsyncMock(return_value=2)
    redis.expire = AsyncMock()
    with patch("app.core.rate_limit.get_redis", return_value=redis):
        await enforce_rate_limit(key="rate:test:1", limit=2, window_seconds=60)
    redis.expire.assert_awaited_once_with("rate:test:1", 60, nx=True)


@pytest.mark.asyncio
async def test_enforce_rate_limit_blocks_when_exceeded() -> None:
    redis = AsyncMock()
    redis.incr = AsyncMock(return_value=3)
    redis.ttl = AsyncMock(return_value=42)
    with (
        patch("app.core.rate_limit.get_redis", return_value=redis),
        pytest.raises(HTTPException) as exc_info,
    ):
        await enforce_rate_limit(key="rate:test:1", limit=2, window_seconds=60)
    assert exc_info.value.status_code == 429
    assert exc_info.value.headers["Retry-After"] == "42"

import os
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import pytest
from app.api import deps
from app.core import rate_limit as rate_limit_module
from app.core.config import DEFAULT_JWT_SECRET, settings
from app.core.rate_limit import client_ip, enforce_rate_limit, rate_limit_by_ip
from fastapi import HTTPException, Request


class FakeRedis:
    """Dict-fake Redis with real TTL state, so postconditions (not mock
    arguments) are asserted at the boundary (R1/R2)."""

    def __init__(self, *, expire_noop: bool = False, ttl_override: Optional[int] = None):
        self.counts: dict[str, int] = {}
        self.ttls: dict[str, int] = {}
        self.expire_noop = expire_noop
        self.ttl_override = ttl_override

    async def eval(self, _script: str, _numkeys: int, key: str, window: int) -> list[int]:
        self.counts[key] = self.counts.get(key, 0) + 1
        if key not in self.ttls and not self.expire_noop:
            if self.ttl_override is not None:
                self.ttls[key] = self.ttl_override
            else:
                self.ttls[key] = int(window)
        return [self.counts[key], self.ttls.get(key, -1)]

    async def incr(self, key: str) -> int:
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    async def expire(self, key: str, seconds: int, nx: bool = False) -> bool:
        if self.expire_noop:
            return False
        if nx and key in self.ttls:
            return False
        self.ttls[key] = seconds
        return True

    async def ttl(self, key: str) -> int:
        if self.ttl_override is not None:
            return self.ttl_override
        if key not in self.counts:
            return -2
        return self.ttls.get(key, -1)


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


@pytest.fixture
def fake_redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(rate_limit_module, "get_redis", lambda f=fake: f)
    return fake


@pytest.mark.asyncio
async def test_enforce_rate_limit_allows_within_and_at_limit(fake_redis) -> None:
    await enforce_rate_limit(key="rate:t", limit=2, window_seconds=60)
    await enforce_rate_limit(key="rate:t", limit=2, window_seconds=60)  # == limit: passes
    assert fake_redis.counts["rate:t"] == 2
    assert fake_redis.ttls["rate:t"] == 60


@pytest.mark.asyncio
async def test_enforce_rate_limit_blocks_over_limit_with_ttl_retry_after(fake_redis) -> None:
    fake_redis.ttls["rate:t"] = 42
    for _ in range(2):
        await enforce_rate_limit(key="rate:t", limit=2, window_seconds=60)
    with pytest.raises(HTTPException) as exc_info:
        await enforce_rate_limit(key="rate:t", limit=2, window_seconds=60)
    assert exc_info.value.status_code == 429
    assert exc_info.value.headers["Retry-After"] == "42"
    # nx=True must not extend the existing window.
    assert fake_redis.ttls["rate:t"] == 42


@pytest.mark.asyncio
async def test_retry_after_floored_to_one_when_ttl_missing(monkeypatch) -> None:
    # TTL -1 (key exists, no expire set) and -2 (key gone): header is still >= 1.
    for ttl_value in (-1, -2):
        fake = FakeRedis(expire_noop=True, ttl_override=ttl_value)
        monkeypatch.setattr(rate_limit_module, "get_redis", lambda f=fake: f)
        with pytest.raises(HTTPException) as exc_info:
            await enforce_rate_limit(key="rate:t", limit=0, window_seconds=60)
        assert exc_info.value.headers["Retry-After"] == "1"


@pytest.mark.asyncio
async def test_expire_nx_restores_ttl_lost_to_crash_between_incr_and_expire(fake_redis) -> None:
    # Simulate a crash after INCR: counter exists, TTL was never set.
    await fake_redis.incr("rate:t")
    assert await fake_redis.ttl("rate:t") == -1

    await enforce_rate_limit(key="rate:t", limit=10, window_seconds=60)

    # The nx-expire on the next request repairs the key instead of leaving
    # it window-less forever.
    assert fake_redis.ttls["rate:t"] == 60


@pytest.mark.asyncio
async def test_chat_messages_rate_limit_keys_by_user_and_configured_limit(
    fake_redis, monkeypatch
) -> None:
    # C6 wiring: the dependency itself (not a mock of it) keys by user.id
    # and enforces the configured limit before any handler runs.
    monkeypatch.setattr(settings, "rate_limit_chat_limit", 2)
    user = SimpleNamespace(id=uuid.uuid4())

    await deps.rate_limit_chat_messages(user=user)
    await deps.rate_limit_chat_messages(user=user)
    with pytest.raises(HTTPException) as exc_info:
        await deps.rate_limit_chat_messages(user=user)

    assert exc_info.value.status_code == 429
    assert list(fake_redis.counts) == [f"rate:chat:{user.id}"]


@pytest.mark.asyncio
async def test_rate_limit_by_ip_blocks_repeated_requests_from_same_client(fake_redis) -> None:
    dependency = rate_limit_by_ip("probe", limit=1, window_seconds=60)

    await dependency(_request())
    with pytest.raises(HTTPException) as exc_info:
        await dependency(_request())

    assert exc_info.value.status_code == 429
    assert list(fake_redis.counts) == ["rate:probe:10.0.0.5"]


@pytest.mark.asyncio
async def test_document_upload_rate_limit_keys_by_admin_and_configured_limit(
    fake_redis, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "rate_limit_documents_upload_limit", 1)
    admin = SimpleNamespace(id=uuid.uuid4())

    assert await deps.rate_limit_document_upload(admin=admin) is admin
    with pytest.raises(HTTPException) as exc_info:
        await deps.rate_limit_document_upload(admin=admin)

    assert exc_info.value.status_code == 429
    assert list(fake_redis.counts) == [f"rate:documents_upload:{admin.id}"]


def test_main_rejects_bad_production_settings_at_startup() -> None:
    # R4 wiring: deleting validate_production_settings(settings) from main.py
    # must fail this test (subprocess import in a production-shaped env).
    backend_dir = Path(__file__).resolve().parent.parent
    # Minimal explicit env (review nit): inherit only what the interpreter
    # needs to start; stray vars cannot shadow `app` or perturb settings.
    env = {
        **{k: os.environ[k] for k in ("PATH", "SystemRoot", "TEMP", "TMP") if k in os.environ},
        "APP_ENV": "production",
        "JWT_SECRET_KEY": DEFAULT_JWT_SECRET,
        "COOKIE_SECURE": "true",
    }
    result = subprocess.run(
        [sys.executable, "-c", "import app.main"],
        cwd=backend_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0
    assert "JWT_SECRET_KEY" in result.stderr

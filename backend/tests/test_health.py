import asyncio

import pytest
from app.api.v1 import health
from fastapi import Response


class FakeSession:
    def __init__(self, *, mode="ok"):
        self.mode = mode

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def execute(self, _statement):
        if self.mode == "hang":
            await asyncio.sleep(30)
        elif self.mode == "fail":
            raise ConnectionError("postgres down")


class FakeRedis:
    def __init__(self, *, mode="ok"):
        self.mode = mode

    async def ping(self):
        if self.mode == "hang":
            await asyncio.sleep(30)
        elif self.mode == "fail":
            raise ConnectionError("redis down")


@pytest.fixture
def deps_ok(monkeypatch):
    state = {"pg": "ok", "redis": "ok", "qdrant": "ok", "minio": True}

    monkeypatch.setattr(health, "CHECK_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(health, "AsyncSessionLocal", lambda: FakeSession(mode=state["pg"]))
    monkeypatch.setattr(health, "get_redis", lambda: FakeRedis(mode=state["redis"]))

    async def qdrant_ping():
        if state["qdrant"] == "hang":
            await asyncio.sleep(30)
        elif state["qdrant"] == "fail":
            raise ConnectionError("qdrant down")

    monkeypatch.setattr(health.qdrant_store, "ping", qdrant_ping)

    def bucket_exists():
        if state["minio"] == "hang":
            import time as _time

            _time.sleep(2)  # > CHECK_TIMEOUT+1 (1.1s); thread ends shortly after
        elif state["minio"] == "fail":
            raise ConnectionError("minio down")
        return state["minio"] if isinstance(state["minio"], bool) else True

    monkeypatch.setattr(health.minio_storage, "check_bucket_exists", bucket_exists)
    return state


@pytest.mark.asyncio
async def test_health_all_ok(deps_ok) -> None:
    response = Response()
    result = await health.health(response)
    assert response.status_code == 200
    assert result.status == "ok"
    assert result.app == "ai-docs"
    assert result.version == "0.1.0"
    assert result.uptime_seconds >= 0
    assert result.checks == {
        "postgres": "ok",
        "redis": "ok",
        "qdrant": "ok",
        "minio": "ok",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key,expected",
    [
        ("pg", "error: ConnectionError"),
        ("redis", "error: ConnectionError"),
        ("qdrant", "error: ConnectionError"),
        ("minio", "error: ConnectionError"),
    ],
)
async def test_health_one_dependency_down_is_degraded_with_its_name(deps_ok, key, expected) -> None:
    check_name = "postgres" if key == "pg" else key
    deps_ok[key] = "fail"
    response = Response()
    result = await health.health(response)
    assert response.status_code == 503
    assert result.status == "degraded"
    assert result.checks[check_name] == expected
    for other, value in result.checks.items():
        if other != check_name:
            assert value == "ok", (other, value)


@pytest.mark.asyncio
async def test_health_missing_bucket_is_degraded(deps_ok) -> None:
    deps_ok["minio"] = False
    response = Response()
    result = await health.health(response)
    assert response.status_code == 503
    assert result.status == "degraded"
    assert result.checks["minio"] == "missing"
    assert result.checks["postgres"] == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key,check_name",
    [("pg", "postgres"), ("redis", "redis"), ("qdrant", "qdrant"), ("minio", "minio")],
)
async def test_health_hanging_dependency_times_out(deps_ok, key, check_name) -> None:
    # H3: every check is timeout-bounded; pin the exact TimeoutError surface.
    deps_ok[key] = "hang"
    response = Response()
    result = await asyncio.wait_for(health.health(response), timeout=10)
    assert response.status_code == 503
    assert result.status == "degraded"
    assert result.checks[check_name] == "error: TimeoutError"
    for other, value in result.checks.items():
        if other != check_name:
            assert value == "ok", (other, value)

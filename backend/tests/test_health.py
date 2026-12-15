import asyncio

import pytest
from app.api.v1 import health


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

    monkeypatch.setattr(health, "AsyncSessionLocal", lambda: FakeSession(mode=state["pg"]))
    monkeypatch.setattr(health, "get_redis", lambda: FakeRedis(mode=state["redis"]))

    async def qdrant_ping():
        if state["qdrant"] == "hang":
            await asyncio.sleep(30)
        elif state["qdrant"] == "fail":
            raise ConnectionError("qdrant down")

    monkeypatch.setattr(health.qdrant_store, "ping", qdrant_ping)
    def bucket_exists():
        if state["minio"] == "fail":
            raise ConnectionError("minio down")
        return state["minio"]

    monkeypatch.setattr(health.minio_storage, "check_bucket_exists", bucket_exists)
    return state


@pytest.mark.asyncio
async def test_health_all_ok(deps_ok) -> None:
    result = await health.health()
    assert result.status == "ok"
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
    result = await health.health()
    assert result.status == "degraded"
    assert result.checks[check_name] == expected
    for other, value in result.checks.items():
        if other != check_name:
            assert value == "ok", (other, value)


@pytest.mark.asyncio
async def test_health_missing_bucket_is_degraded(deps_ok) -> None:
    deps_ok["minio"] = False
    result = await health.health()
    assert result.status == "degraded"
    assert result.checks["minio"] == "missing"
    assert result.checks["postgres"] == "ok"


@pytest.mark.asyncio
async def test_health_hanging_postgres_times_out(deps_ok) -> None:
    # H3: before the fix the PG check had no timeout and health hung forever.
    deps_ok["pg"] = "hang"
    result = await asyncio.wait_for(health.health(), timeout=10)
    assert result.status == "degraded"
    assert result.checks["postgres"].startswith("error:")


@pytest.mark.asyncio
async def test_health_hanging_qdrant_times_out(deps_ok) -> None:
    deps_ok["qdrant"] = "hang"
    result = await asyncio.wait_for(health.health(), timeout=10)
    assert result.status == "degraded"
    assert result.checks["qdrant"].startswith("error:")
    assert result.checks["redis"] == "ok"

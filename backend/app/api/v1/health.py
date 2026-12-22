import asyncio
import time

from fastapi import APIRouter, Response, status
from sqlalchemy import text

from app.core.config import settings
from app.core.redis import get_redis
from app.db.session import AsyncSessionLocal
from app.schemas.health import HealthResponse
from app.services import minio_storage, qdrant_store

router = APIRouter(tags=["health"])

CHECK_TIMEOUT_SECONDS = 3
STARTED_AT = time.monotonic()


@router.get(
    "/health",
    response_model=HealthResponse,
    responses={503: {"description": "One or more dependencies are degraded"}},
)
async def health(response: Response) -> HealthResponse:
    checks = {}

    try:

        async def _pg_check() -> None:
            async with AsyncSessionLocal() as session:
                await session.execute(text("SELECT 1"))

        await asyncio.wait_for(_pg_check(), timeout=CHECK_TIMEOUT_SECONDS)
        checks["postgres"] = "ok"
    except Exception as exc:
        checks["postgres"] = f"error: {exc.__class__.__name__}"

    try:
        await asyncio.wait_for(get_redis().ping(), timeout=CHECK_TIMEOUT_SECONDS)
        checks["redis"] = "ok"
    except Exception as exc:
        checks["redis"] = f"error: {exc.__class__.__name__}"

    try:
        await asyncio.wait_for(qdrant_store.ping(), timeout=CHECK_TIMEOUT_SECONDS)
        checks["qdrant"] = "ok"
    except Exception as exc:
        checks["qdrant"] = f"error: {exc.__class__.__name__}"

    try:
        bucket_exists = await asyncio.wait_for(
            asyncio.to_thread(minio_storage.check_bucket_exists),
            timeout=CHECK_TIMEOUT_SECONDS + 1,
        )
        checks["minio"] = "ok" if bucket_exists else "missing"
    except Exception as exc:
        checks["minio"] = f"error: {exc.__class__.__name__}"

    status_value = "ok" if all(value == "ok" for value in checks.values()) else "degraded"
    if status_value != "ok":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return HealthResponse(
        status=status_value,
        app=settings.app_name,
        version=settings.app_version,
        uptime_seconds=int(time.monotonic() - STARTED_AT),
        env=settings.app_env,
        checks=checks,
    )

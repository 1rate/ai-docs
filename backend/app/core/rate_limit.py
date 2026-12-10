from typing import Callable

from fastapi import HTTPException, Request, status

from app.core.config import settings
from app.services.queue import get_redis


def client_ip(request: Request) -> str:
    if settings.trusted_proxy:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            # Only the trusted proxy's last entry is authoritative: the client
            # can put anything in the leading (spoofable) entries.
            return forwarded.split(",")[-1].strip() or "unknown"
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


async def enforce_rate_limit(*, key: str, limit: int, window_seconds: int) -> None:
    redis = get_redis()
    count = await redis.incr(key)
    # nx=True restores a missing TTL without extending an existing one (#10).
    await redis.expire(key, window_seconds, nx=True)
    if count > limit:
        ttl = await redis.ttl(key)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded",
            headers={"Retry-After": str(max(ttl, 1))},
        )


def rate_limit_by_ip(scope: str, *, limit: int, window_seconds: int) -> Callable:
    async def dependency(request: Request) -> None:
        key = f"rate:{scope}:{client_ip(request)}"
        await enforce_rate_limit(
            key=key,
            limit=limit,
            window_seconds=window_seconds,
        )

    return dependency

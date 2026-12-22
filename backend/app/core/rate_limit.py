from typing import Callable

from fastapi import HTTPException, Request, status

from app.core.config import settings
from app.core.redis import get_redis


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


_RATE_LIMIT_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if redis.call('TTL', KEYS[1]) < 0 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return {count, redis.call('TTL', KEYS[1])}
"""


async def enforce_rate_limit(*, key: str, limit: int, window_seconds: int) -> None:
    # One script = one round trip: the counter can never be created without a TTL.
    count, ttl = await get_redis().eval(_RATE_LIMIT_SCRIPT, 1, key, window_seconds)
    if int(count) > limit:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded",
            headers={"Retry-After": str(max(int(ttl), 1))},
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

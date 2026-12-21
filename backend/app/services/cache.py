import json
import logging
from typing import Any

from app.core.redis import get_redis

logger = logging.getLogger(__name__)

INDEX_VERSION_KEY = "cache:index_version"


async def get_index_version() -> str:
    try:
        version = await get_redis().get(INDEX_VERSION_KEY)
        return version or "0"
    except Exception:
        logger.warning("Failed to read index version from cache", exc_info=True)
        return "0"


async def bump_index_version() -> None:
    try:
        await get_redis().incr(INDEX_VERSION_KEY)
    except Exception:
        # Without the bump an old search cache entry lives until its TTL.
        logger.warning(
            "Failed to bump index version: cached search results may be stale until TTL",
            exc_info=True,
        )


async def cache_get_json(key: str) -> Any | None:
    try:
        raw = await get_redis().get(key)
    except Exception:
        logger.warning("Cache read failed for %s", key, exc_info=True)
        return None
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Corrupted cache value for %s", key)
        return None


async def cache_set_json(key: str, value: Any, ttl_seconds: int) -> None:
    if ttl_seconds <= 0:
        return
    try:
        await get_redis().set(key, json.dumps(value, ensure_ascii=False), ex=ttl_seconds)
    except Exception:
        logger.warning("Cache write failed for %s", key, exc_info=True)

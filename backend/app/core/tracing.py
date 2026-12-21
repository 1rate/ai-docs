from functools import lru_cache
from typing import Optional

from langfuse import Langfuse

from app.core.config import settings


def langfuse_enabled() -> bool:
    return bool(settings.langfuse_public_key and settings.langfuse_secret_key)


@lru_cache
def get_langfuse() -> Optional[Langfuse]:
    if not langfuse_enabled():
        return None
    return Langfuse(
        public_key=settings.langfuse_public_key,
        secret_key=settings.langfuse_secret_key,
        host=settings.langfuse_host,
    )


def current_trace_id() -> Optional[str]:
    client = get_langfuse()
    return client.get_current_trace_id() if client else None


def flush_langfuse() -> None:
    client = get_langfuse()
    if client is not None:
        client.flush()

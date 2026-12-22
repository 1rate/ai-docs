import hashlib

import httpx

from app.core.config import settings
from app.services import cache


def _cache_key(text: str) -> str:
    # Provider and dimensions must be part of the key: the same model name on
    # another upstream or with another size returns different vectors.
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return (
        f"cache:emb:{settings.embedding_api_base or settings.llm_api_base}:"
        f"{settings.embedding_model}:{settings.embedding_dimensions}:{digest}"
    )


async def embed_texts(texts: list[str]) -> list[list[float]]:
    if not texts:
        return []

    cached: dict[int, list[float]] = {}
    pending: list[tuple[int, str]] = []
    # Cache only single-text calls (query embeddings; a one-chunk document is
    # harmless): caching every chunk of a large document would write tens of
    # megabytes of vectors to Redis per upload.
    use_cache = settings.cache_enabled and len(texts) == 1
    if use_cache:
        for index, text in enumerate(texts):
            hit = await cache.cache_get_json(_cache_key(text))
            if isinstance(hit, list):
                cached[index] = hit
            else:
                pending.append((index, text))
    else:
        pending = list(enumerate(texts))

    if not pending:
        return [cached[index] for index in range(len(texts))]

    api_key = settings.embedding_api_key or settings.llm_api_key
    if not api_key:
        raise RuntimeError("LLM_API_KEY is not configured")

    api_base = settings.embedding_api_base or settings.llm_api_base
    url = api_base.rstrip("/") + "/embeddings"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    vectors: list[list[float]] = []
    batch_size = 64
    pending_texts = [text for _, text in pending]
    async with httpx.AsyncClient(timeout=60.0) as client:
        for i in range(0, len(pending_texts), batch_size):
            batch = pending_texts[i : i + batch_size]
            response = await client.post(
                url,
                headers=headers,
                json={
                    "model": settings.embedding_model,
                    "input": batch,
                },
            )
            response.raise_for_status()
            payload = response.json()
            items = sorted(payload["data"], key=lambda item: item["index"])
            for item in items:
                vectors.append(item["embedding"])
    if len(vectors) != len(pending_texts):
        raise RuntimeError(
            f"Embedding service returned {len(vectors)} vectors for {len(pending_texts)} texts"
        )

    for (index, text), vector in zip(pending, vectors):
        cached[index] = vector
        if use_cache:
            await cache.cache_set_json(
                _cache_key(text), vector, settings.cache_embedding_ttl_seconds
            )

    return [cached[index] for index in range(len(texts))]

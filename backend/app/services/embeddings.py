import httpx

from app.core.config import settings


async def embed_texts(texts: list[str]) -> list[list[float]]:
    if not texts:
        return []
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
    async with httpx.AsyncClient(timeout=60.0) as client:
        for i in range(0, len(texts), batch_size):
            batch = texts[i : i + batch_size]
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
    if len(vectors) != len(texts):
        raise RuntimeError(
            f"Embedding service returned {len(vectors)} vectors for {len(texts)} texts"
        )
    return vectors

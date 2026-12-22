import asyncio
from functools import lru_cache

from fastembed import SparseTextEmbedding
from qdrant_client import models

from app.core.config import settings


@lru_cache
def _get_model() -> SparseTextEmbedding:
    # SparseTextEmbedding accepts `language` through **kwargs; for Qdrant/bm25
    # it selects the Snowball stemmer (English by default).
    return SparseTextEmbedding(
        model_name=settings.sparse_model,
        language=settings.sparse_language,
    )


def warmup() -> None:
    """Load the sparse model and run one tiny embedding at startup.

    Downloads the model into FASTEMBED_CACHE_PATH once (e.g. the shared compose
    volume) instead of paying for it on the first upload or search.
    """
    list(_get_model().embed(["warmup"]))


def _embed_documents_sync(texts: list[str]) -> list[models.SparseVector]:
    return [
        models.SparseVector(indices=vector.indices.tolist(), values=vector.values.tolist())
        for vector in _get_model().embed(texts)
    ]


def _embed_query_sync(text: str) -> models.SparseVector:
    vector = next(iter(_get_model().query_embed(text)))
    return models.SparseVector(indices=vector.indices.tolist(), values=vector.values.tolist())


async def embed_sparse_documents(texts: list[str]) -> list[models.SparseVector]:
    if not texts:
        return []
    return await asyncio.to_thread(_embed_documents_sync, texts)


async def embed_sparse_query(text: str) -> models.SparseVector:
    return await asyncio.to_thread(_embed_query_sync, text)

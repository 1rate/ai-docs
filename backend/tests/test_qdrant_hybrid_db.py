import os
import uuid

import pytest
from app.core.config import settings
from app.services import qdrant_store
from app.services.sparse_embeddings import embed_sparse_documents
from qdrant_client import AsyncQdrantClient, models

pytestmark = pytest.mark.skipif(
    not os.getenv("QDRANT_URL"),
    reason="QDRANT_URL not set",
)


def _one_hot(position: int) -> list[float]:
    vector = [0.0] * settings.embedding_dimensions
    vector[position] = 1.0
    return vector


@pytest.mark.asyncio
async def test_hybrid_rrf_finds_sparse_match(monkeypatch) -> None:
    collection = f"test_hybrid_{uuid.uuid4().hex}"
    client = AsyncQdrantClient(url=settings.qdrant_url, check_compatibility=False, timeout=120)
    monkeypatch.setattr(settings, "qdrant_collection", collection)
    monkeypatch.setattr(qdrant_store, "get_qdrant_client", lambda: client)
    monkeypatch.setattr(qdrant_store, "_ensure_done", False)

    try:
        contents = ["статья 12 оплата труда", "ответственность сторон"]
        chunk_ids = [uuid.uuid4(), uuid.uuid4()]
        sparse_vectors = await embed_sparse_documents(contents)

        # Enough decoys that the dense prefetch (limit * 4 = 20) is filled by
        # points unrelated to the query, so only BM25 can bring chunk A in.
        decoys = 24
        decoy_ids = [uuid.uuid4() for _ in range(decoys)]
        decoy_contents = [f"прочий раздел {position}" for position in range(decoys)]
        decoy_sparse = await embed_sparse_documents(decoy_contents)

        await qdrant_store.upsert_chunks(
            document_id=uuid.uuid4(),
            chunk_ids=chunk_ids + decoy_ids,
            contents=contents + decoy_contents,
            embeddings=[_one_hot(0), _one_hot(1)] + [_one_hot(1)] * decoys,
            chunk_indexes=list(range(2 + decoys)),
            embedding_model=settings.embedding_model,
            sparse_model=settings.sparse_model,
            sparse_vectors=sparse_vectors + decoy_sparse,
        )

        # Dense query is the decoys' vector and the query uses the inflected
        # form "статьи 12": only the Russian BM25 sparse branch finds chunk A.
        hits = await qdrant_store.search_similar("статьи 12", _one_hot(1), limit=5)

        hit_ids = {str(hit.id) for hit in hits}
        assert str(chunk_ids[0]) in hit_ids
        assert all(isinstance(hit, models.ScoredPoint) for hit in hits)
    finally:
        await client.delete_collection(collection)
        await client.close()
        monkeypatch.setattr(qdrant_store, "_ensure_done", False)

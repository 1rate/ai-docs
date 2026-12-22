import asyncio
import hashlib
import json
import logging
from functools import lru_cache
from typing import Any, Optional
from uuid import UUID

from qdrant_client import AsyncQdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse

from app.core.config import settings
from app.services import cache
from app.services.sparse_embeddings import embed_sparse_query

logger = logging.getLogger(__name__)


@lru_cache
def get_qdrant_client() -> AsyncQdrantClient:
    kwargs: dict[str, Any] = {
        "url": settings.qdrant_url,
        "check_compatibility": False,
    }
    if settings.qdrant_api_key:
        kwargs["api_key"] = settings.qdrant_api_key
    return AsyncQdrantClient(**kwargs)


def _is_legacy_dense_only(collection: models.CollectionInfo) -> bool:
    vectors = collection.config.params.vectors
    if not isinstance(vectors, dict) or "dense" not in vectors:
        return True
    sparse = collection.config.params.sparse_vectors
    return not sparse or "bm25" not in sparse


def _collection_schema_problem(info: models.CollectionInfo) -> Optional[str]:
    if _is_legacy_dense_only(info):
        return "Legacy Qdrant collection schema; drop or rename the collection and reindex"
    vectors = info.config.params.vectors
    dense = vectors.get("dense") if isinstance(vectors, dict) else None
    size = getattr(dense, "size", None)
    if size is not None and size != settings.embedding_dimensions:
        return (
            f"dense vector size {size} does not match configured "
            f"EMBEDDING_DIMENSIONS={settings.embedding_dimensions}"
        )
    return None


async def collection_schema_problem() -> Optional[str]:
    """Describe why the configured collection cannot serve search, or None if it can.

    A missing collection is reported too: on a fresh deployment it is created lazily by
    the first upload, but admin status must not call documents indexed when the
    collection search will query does not exist.
    """
    client = get_qdrant_client()
    exists = await client.collection_exists(settings.qdrant_collection)
    if not exists:
        return "collection does not exist"
    info = await client.get_collection(settings.qdrant_collection)
    return _collection_schema_problem(info)


async def warn_if_collection_schema_is_legacy() -> None:
    try:
        problem = await collection_schema_problem()
    except Exception:
        logger.warning(
            "Could not verify Qdrant collection %s at startup",
            settings.qdrant_collection,
            exc_info=True,
        )
        return
    if problem is not None and problem != "collection does not exist":
        logger.warning("Qdrant collection %s: %s", settings.qdrant_collection, problem)


async def ensure_collection() -> None:
    client = get_qdrant_client()
    exists = await client.collection_exists(settings.qdrant_collection)
    if exists:
        info = await client.get_collection(settings.qdrant_collection)
        problem = _collection_schema_problem(info)
        if problem is not None:
            raise RuntimeError(problem)
        return
    try:
        await client.create_collection(
            collection_name=settings.qdrant_collection,
            vectors_config={
                "dense": models.VectorParams(
                    size=settings.embedding_dimensions,
                    distance=models.Distance.COSINE,
                )
            },
            sparse_vectors_config={"bm25": models.SparseVectorParams(modifier=models.Modifier.IDF)},
        )
    except UnexpectedResponse as exc:
        if exc.status_code != 409:
            raise
        # Another process won the create race; verify its schema and still run
        # the idempotent payload-index calls in case it died before creating them.
        info = await client.get_collection(settings.qdrant_collection)
        problem = _collection_schema_problem(info)
        if problem is not None:
            raise RuntimeError(problem) from exc
    for field_name in ("document_id", "embedding_model", "sparse_model"):
        await client.create_payload_index(
            collection_name=settings.qdrant_collection,
            field_name=field_name,
            field_schema=models.PayloadSchemaType.KEYWORD,
        )


_ensure_lock = asyncio.Lock()
_ensure_done = False


async def _ensure_collection_once() -> None:
    # A fresh deployment has never uploaded, so the collection only appears
    # when something asks for it. Retried per process until it succeeds.
    global _ensure_done
    if _ensure_done:
        return
    async with _ensure_lock:
        if _ensure_done:
            return
        await ensure_collection()
        _ensure_done = True


async def upsert_chunks(
    *,
    document_id: UUID,
    chunk_ids: list[UUID],
    contents: list[str],
    embeddings: list[list[float]],
    chunk_indexes: list[int],
    embedding_model: str,
    sparse_model: str,
    sparse_vectors: list[models.SparseVector],
    document_metadata: Optional[dict[str, Any]] = None,
    locations: Optional[list[dict[str, Any]]] = None,
) -> None:
    lengths = {
        len(chunk_ids),
        len(contents),
        len(embeddings),
        len(chunk_indexes),
        len(sparse_vectors),
    }
    if locations is not None:
        lengths.add(len(locations))
    if len(lengths) != 1:
        raise ValueError(
            "chunk_ids, contents, embeddings, chunk_indexes and sparse_vectors "
            f"must have equal lengths, got {len(chunk_ids)}, {len(contents)}, "
            f"{len(embeddings)}, {len(chunk_indexes)}, {len(sparse_vectors)}"
        )
    await ensure_collection()
    points = []
    for position, (chunk_id, content, embedding, chunk_index, sparse_vector) in enumerate(
        zip(chunk_ids, contents, embeddings, chunk_indexes, sparse_vectors)
    ):
        payload: dict[str, Any] = {
            "document_id": str(document_id),
            "chunk_id": str(chunk_id),
            "chunk_index": chunk_index,
            "content": content,
            "embedding_model": embedding_model,
            "sparse_model": sparse_model,
            **{key: value for key, value in (document_metadata or {}).items() if value is not None},
        }
        if locations is not None:
            payload.update(
                {key: value for key, value in locations[position].items() if value is not None}
            )
        points.append(
            models.PointStruct(
                id=str(chunk_id),
                vector={"dense": embedding, "bm25": sparse_vector},
                payload=payload,
            )
        )
    await get_qdrant_client().upsert(
        collection_name=settings.qdrant_collection,
        points=points,
    )


async def delete_by_document_id(document_id: UUID) -> None:
    client = get_qdrant_client()
    exists = await client.collection_exists(settings.qdrant_collection)
    if not exists:
        return
    await client.delete(
        collection_name=settings.qdrant_collection,
        points_selector=models.FilterSelector(
            filter=models.Filter(
                must=[
                    models.FieldCondition(
                        key="document_id",
                        match=models.MatchValue(value=str(document_id)),
                    )
                ]
            )
        ),
    )


async def delete_points(point_ids: list[UUID]) -> None:
    if not point_ids:
        return
    await get_qdrant_client().delete(
        collection_name=settings.qdrant_collection,
        points_selector=models.PointIdsList(points=[str(point_id) for point_id in point_ids]),
    )


async def _search_cache_key(query_text: str, limit: int, document_id: Optional[UUID]) -> str:
    query_digest = hashlib.sha256(query_text.encode("utf-8")).hexdigest()
    filter_digest = hashlib.sha256(
        json.dumps(
            {"document_id": str(document_id) if document_id else None}, sort_keys=True
        ).encode("utf-8")
    ).hexdigest()
    embedding_base = settings.embedding_api_base or settings.llm_api_base
    return (
        "cache:search:"
        f"{settings.qdrant_collection}:{settings.embedding_model}:{embedding_base}:"
        f"{settings.sparse_model}:{settings.sparse_language}:"
        f"{await cache.get_index_version()}:{query_digest}:{limit}:{filter_digest}"
    )


async def search_similar(
    query_text: str,
    query_embedding: list[float],
    *,
    limit: int = 5,
    document_id: Optional[UUID] = None,
) -> list[models.ScoredPoint]:
    cache_key = None
    if settings.cache_enabled:
        cache_key = await _search_cache_key(query_text, limit, document_id)
        cached = await cache.cache_get_json(cache_key)
        if isinstance(cached, list):
            return [
                models.ScoredPoint(
                    id=item["id"],
                    version=0,
                    score=item["score"],
                    payload=item["payload"],
                    vector=None,
                )
                for item in cached
            ]
    await _ensure_collection_once()
    must = [
        models.FieldCondition(
            key="embedding_model",
            match=models.MatchValue(value=settings.embedding_model),
        ),
        models.FieldCondition(
            key="sparse_model",
            match=models.MatchValue(value=settings.sparse_model),
        ),
    ]
    if document_id is not None:
        must.append(
            models.FieldCondition(
                key="document_id",
                match=models.MatchValue(value=str(document_id)),
            )
        )
    qdrant_filter = models.Filter(must=must)
    result = await get_qdrant_client().query_points(
        collection_name=settings.qdrant_collection,
        prefetch=[
            models.Prefetch(
                query=query_embedding,
                using="dense",
                limit=limit * 4,
                filter=qdrant_filter,
            ),
            models.Prefetch(
                query=await embed_sparse_query(query_text),
                using="bm25",
                limit=limit * 4,
                filter=qdrant_filter,
            ),
        ],
        query=models.FusionQuery(fusion=models.Fusion.RRF),
        limit=limit,
        with_payload=True,
    )
    points = list(result.points)
    if cache_key is not None:
        await cache.cache_set_json(
            cache_key,
            [
                {"id": str(point.id), "score": point.score, "payload": point.payload}
                for point in points
            ],
            settings.cache_search_ttl_seconds,
        )
    return points


async def ping() -> None:
    await get_qdrant_client().get_collections()


async def snapshot_points(point_ids: list[UUID]) -> list[models.Record]:
    """Current vectors+payloads for point ids; lets a failed reindex restore
    points it overwrote in place before the DB write landed (I7)."""
    if not point_ids:
        return []
    await ensure_collection()
    return await get_qdrant_client().retrieve(
        collection_name=settings.qdrant_collection,
        ids=[str(point_id) for point_id in point_ids],
        with_payload=True,
        with_vectors=True,
    )


async def restore_points(points: list) -> None:
    if not points:
        return
    restored = [
        models.PointStruct(id=point.id, vector=point.vector, payload=point.payload)
        for point in points
    ]
    await get_qdrant_client().upsert(
        collection_name=settings.qdrant_collection,
        points=restored,
    )

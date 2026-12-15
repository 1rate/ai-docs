import asyncio
from functools import lru_cache
from typing import Any, Optional
from uuid import UUID

from qdrant_client import AsyncQdrantClient, models

from app.core.config import settings


@lru_cache
def get_qdrant_client() -> AsyncQdrantClient:
    kwargs: dict[str, Any] = {
        "url": settings.qdrant_url,
        "check_compatibility": False,
    }
    if settings.qdrant_api_key:
        kwargs["api_key"] = settings.qdrant_api_key
    return AsyncQdrantClient(**kwargs)


async def ensure_collection() -> None:
    client = get_qdrant_client()
    exists = await client.collection_exists(settings.qdrant_collection)
    if exists:
        return
    await client.create_collection(
        collection_name=settings.qdrant_collection,
        vectors_config=models.VectorParams(
            size=settings.embedding_dimensions,
            distance=models.Distance.COSINE,
        ),
    )
    await client.create_payload_index(
        collection_name=settings.qdrant_collection,
        field_name="document_id",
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
    locations: Optional[list[dict[str, Any]]] = None,
) -> None:
    lengths = {len(chunk_ids), len(contents), len(embeddings), len(chunk_indexes)}
    if locations is not None:
        lengths.add(len(locations))
    if len(lengths) != 1:
        raise ValueError(
            "chunk_ids, contents, embeddings and chunk_indexes must have "
            f"equal lengths, got {len(chunk_ids)}, {len(contents)}, "
            f"{len(embeddings)}, {len(chunk_indexes)}"
        )
    await ensure_collection()
    points = []
    for position, (chunk_id, content, embedding, chunk_index) in enumerate(
        zip(chunk_ids, contents, embeddings, chunk_indexes)
    ):
        payload: dict[str, Any] = {
            "document_id": str(document_id),
            "chunk_id": str(chunk_id),
            "chunk_index": chunk_index,
            "content": content,
        }
        if locations is not None:
            payload.update(
                {key: value for key, value in locations[position].items() if value is not None}
            )
        points.append(models.PointStruct(id=str(chunk_id), vector=embedding, payload=payload))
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


async def search_similar(
    query_embedding: list[float],
    *,
    limit: int = 5,
    document_id: Optional[UUID] = None,
) -> list[models.ScoredPoint]:
    await _ensure_collection_once()
    # document_id is reserved for restricting search to one document while
    # excluding its draft/retired editions; the only current caller
    # (rag.answer_question) does not pass it yet.
    query_filter = None
    if document_id is not None:
        query_filter = models.Filter(
            must=[
                models.FieldCondition(
                    key="document_id",
                    match=models.MatchValue(value=str(document_id)),
                )
            ]
        )
    result = await get_qdrant_client().query_points(
        collection_name=settings.qdrant_collection,
        query=query_embedding,
        limit=limit,
        query_filter=query_filter,
        with_payload=True,
    )
    return list(result.points)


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
        with_vector=True,
    )


async def restore_points(points: list) -> None:
    if not points:
        return
    await get_qdrant_client().upsert(
        collection_name=settings.qdrant_collection,
        points=points,
    )

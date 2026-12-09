import asyncio
import hashlib
import uuid
from typing import Optional

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.chunk import DocumentChunk
from app.models.document import Document
from app.services import minio_storage, qdrant_store
from app.services.chunking import split_text
from app.services.embeddings import embed_texts
from app.services.text_extract import extract_text


def _content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


async def index_document(db: AsyncSession, document: Document) -> int:
    raw = await asyncio.to_thread(minio_storage.download_file, document.storage_key)
    text = await asyncio.to_thread(
        extract_text,
        raw=raw,
        content_type=document.mime_type or "",
        filename=document.filename,
    )
    if not text.strip():
        raise ValueError("No extractable text in document")

    chunks = split_text(text)
    if not chunks:
        raise ValueError("No chunks produced from document")

    # Raises on a partial response, before anything is written or deleted.
    embeddings = await embed_texts(chunks)

    existing_result = await db.execute(
        select(DocumentChunk).where(DocumentChunk.document_id == document.id)
    )
    existing = {row.chunk_index: row for row in existing_result.scalars().all()}
    old_point_ids = {row.qdrant_point_id for row in existing.values()}

    chunk_hashes = [_content_hash(content) for content in chunks]
    # A Qdrant point is the chunk row itself, so citations keep a valid
    # DocumentChunk.id. Row ids stay stable across reindexing.
    point_ids = [
        existing[index].id if index in existing else uuid.uuid4() for index in range(len(chunks))
    ]
    new_point_ids = set(point_ids)

    # New vectors first, so a failure below never leaves a document without vectors.
    await qdrant_store.upsert_chunks(
        document_id=document.id,
        chunk_ids=point_ids,
        contents=chunks,
        embeddings=embeddings,
        chunk_indexes=list(range(len(chunks))),
    )

    try:
        for index, content in enumerate(chunks):
            row = existing.get(index)
            if row is None:
                row = DocumentChunk(
                    id=point_ids[index],
                    document_id=document.id,
                    chunk_index=index,
                )
                db.add(row)
            row.content = content
            row.content_hash = chunk_hashes[index]
            row.token_count = len(content.split())
            row.qdrant_point_id = point_ids[index]
            row.embedding_model = settings.embedding_model
        await db.execute(
            delete(DocumentChunk).where(
                DocumentChunk.document_id == document.id,
                DocumentChunk.chunk_index >= len(chunks),
            )
        )
        await db.flush()
    except Exception:
        # Only vectors created by this run can be orphaned here.
        await qdrant_store.delete_points(
            [point_id for point_id in point_ids if point_id not in old_point_ids]
        )
        raise

    await qdrant_store.delete_points(
        [point_id for point_id in old_point_ids if point_id not in new_point_ids]
    )

    document.chunk_count = len(chunks)
    return len(chunks)


async def get_document_or_none(
    db: AsyncSession,
    document_id: uuid.UUID,
) -> Optional[Document]:
    result = await db.execute(select(Document).where(Document.id == document_id))
    return result.scalar_one_or_none()

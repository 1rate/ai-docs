import asyncio
import hashlib
import logging
import uuid
from typing import Optional

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.chunk import DocumentChunk
from app.models.document import Document
from app.models.document_index_status import DocumentIndexStatus
from app.services import minio_storage, qdrant_store
from app.services.chunking import split_pages
from app.services.embeddings import embed_texts
from app.services.sparse_embeddings import embed_sparse_documents
from app.services.text_extract import extract_pages

logger = logging.getLogger(__name__)


def _content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


async def index_document(db: AsyncSession, document: Document) -> int:
    raw = await asyncio.to_thread(minio_storage.download_file, document.storage_key)
    pages = await asyncio.to_thread(
        extract_pages,
        raw=raw,
        content_type=document.mime_type or "",
        filename=document.filename,
    )
    if not any(page.text.strip() for page in pages):
        raise ValueError("No extractable text in document")

    text_chunks = split_pages(pages)
    if not text_chunks:
        raise ValueError("No chunks produced from document")
    contents = [chunk.content for chunk in text_chunks]

    # Raises on a partial response, before anything is written or deleted.
    embeddings = await embed_texts(contents)
    sparse_vectors = await embed_sparse_documents(contents)

    existing_result = await db.execute(
        select(DocumentChunk).where(DocumentChunk.document_id == document.id)
    )
    existing = {row.chunk_index: row for row in existing_result.scalars().all()}
    old_point_ids = {row.qdrant_point_id for row in existing.values()}

    chunk_hashes = [_content_hash(content) for content in contents]
    # A Qdrant point is the chunk row itself, so citations keep a valid
    # DocumentChunk.id. Row ids stay stable across reindexing.
    point_ids = [
        existing[index].id if index in existing else uuid.uuid4() for index in range(len(contents))
    ]
    new_point_ids = set(point_ids)
    locations = [
        {
            "page_number": chunk.page_number,
            "section_title": chunk.section_title,
            "section_number": chunk.section_number,
            "char_start": chunk.char_start,
            "char_end": chunk.char_end,
        }
        for chunk in text_chunks
    ]

    # Snapshot points this run is about to overwrite in place, so a DB failure
    # below can put the old vectors back instead of leaving PG<->Qdrant split (I7).
    overwritten_ids = [point_id for point_id in point_ids if point_id in old_point_ids]
    overwritten_snapshot = await qdrant_store.snapshot_points(overwritten_ids)
    # PG rows whose Qdrant point is already missing (pre-existing divergence):
    # this run creates the point, so rollback must delete it, not restore it.
    snapshot_ids = {uuid.UUID(str(point.id)) for point in overwritten_snapshot}
    missing_overwritten_ids = {pid for pid in overwritten_ids if pid not in snapshot_ids}

    # New vectors first, so a failure below never leaves a document without vectors.
    await qdrant_store.upsert_chunks(
        document_id=document.id,
        chunk_ids=point_ids,
        contents=contents,
        embeddings=embeddings,
        chunk_indexes=list(range(len(contents))),
        embedding_model=settings.embedding_model,
        sparse_model=settings.sparse_model,
        sparse_vectors=sparse_vectors,
        document_metadata={
            "doc_type": document.doc_type,
            "doc_number": document.doc_number,
            "doc_date": document.doc_date.isoformat() if document.doc_date else None,
            "jurisdiction": document.jurisdiction,
        },
        locations=locations,
    )

    try:
        for index, content in enumerate(contents):
            chunk = text_chunks[index]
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
            row.page_number = chunk.page_number
            row.section_title = chunk.section_title
            row.section_number = chunk.section_number
            row.char_start = chunk.char_start
            row.char_end = chunk.char_end
            row.qdrant_point_id = point_ids[index]
            row.embedding_model = settings.embedding_model
        await db.execute(
            delete(DocumentChunk).where(
                DocumentChunk.document_id == document.id,
                DocumentChunk.chunk_index >= len(contents),
            )
        )
        await _mark_index_current(db, document, chunk_count=len(contents))
        await db.flush()
    except Exception:
        # Roll Qdrant back to the pre-run state: drop vectors created by this
        # run and restore the ones overwritten in place.
        # Each rollback step guarded independently: a failing delete must not
        # skip restore or mask the original DB error.
        try:
            await qdrant_store.delete_points(
                [
                    point_id
                    for point_id in point_ids
                    if point_id not in old_point_ids or point_id in missing_overwritten_ids
                ]
            )
        except Exception:
            logger.exception("Failed to delete new vectors for %s", document.id)
        try:
            await qdrant_store.restore_points(overwritten_snapshot)
        except Exception:
            logger.exception("Failed to restore overwritten vectors for %s", document.id)
        raise

    await qdrant_store.delete_points(
        [point_id for point_id in old_point_ids if point_id not in new_point_ids]
    )

    document.chunk_count = len(contents)
    is_pdf = (document.mime_type or "") == "application/pdf" or document.filename.lower().endswith(
        ".pdf"
    )
    document.page_count = len(pages) if is_pdf else None
    return len(contents)


async def _mark_index_current(db: AsyncSession, document: Document, *, chunk_count: int) -> None:
    # Current-index pointer: exactly one current index per document, so search
    # can tell which vector copy is live before an atomic rebuild swaps it in,
    # and maintenance can spot copies left behind by a model change. Other
    # collections of the same document stop being current here.
    # Writer-only for now: nothing reads DocumentIndexStatus yet. Keeping the
    # writer from day one avoids a hole in index history.
    result = await db.execute(
        select(DocumentIndexStatus).where(DocumentIndexStatus.document_id == document.id)
    )
    rows = list(result.scalars().all())
    current: Optional[DocumentIndexStatus] = None
    cleared = False
    for row in rows:
        if row.qdrant_collection == settings.qdrant_collection:
            current = row
        else:
            if row.is_current:
                row.is_current = False
                cleared = True
    # Clear the old pointer first so the partial unique index on is_current
    # never sees two current rows in the same flush.
    if cleared:
        await db.flush()
    if current is None:
        db.add(
            DocumentIndexStatus(
                document_id=document.id,
                qdrant_collection=settings.qdrant_collection,
                embedding_model=settings.embedding_model,
                sparse_model=settings.sparse_model,
                chunk_count=chunk_count,
                is_current=True,
            )
        )
        return
    current.embedding_model = settings.embedding_model
    current.sparse_model = settings.sparse_model
    current.chunk_count = chunk_count
    current.is_current = True


async def get_document_or_none(db: AsyncSession, document_id: uuid.UUID) -> Optional[Document]:
    result = await db.execute(select(Document).where(Document.id == document_id))
    return result.scalar_one_or_none()

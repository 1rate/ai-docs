import asyncio
import logging
import time
import uuid

from sqlalchemy import select, update

from app.db.session import AsyncSessionLocal
from app.models.document import Document
from app.models.enums import DocumentStatus
from app.services.indexing import get_document_or_none, index_document
from app.services.queue import dequeue_document_indexing, enqueue_document_indexing

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("indexer")


async def requeue_stale_documents() -> int:
    """Return documents left pending/processing by a previous run to the queue."""
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(Document.id).where(
                Document.status.in_([DocumentStatus.processing, DocumentStatus.pending])
            )
        )
        document_ids = list(result.scalars().all())
        if document_ids:
            await db.execute(
                update(Document)
                .where(Document.id.in_(document_ids))
                .values(status=DocumentStatus.pending)
            )
            await db.commit()

    # shortcut: documents still in Redis get queued twice; the single worker just
    # re-indexes them, dedupe if workers are scaled out.
    for document_id in document_ids:
        try:
            await enqueue_document_indexing(str(document_id))
        except Exception:
            logger.warning("Failed to enqueue stale document %s", document_id, exc_info=True)

    logger.info("Requeued %s stale documents", len(document_ids))
    return len(document_ids)


async def process_document(document_id: str) -> None:
    try:
        doc_uuid = uuid.UUID(document_id)
    except ValueError:
        logger.warning("Invalid document id in queue: %s", document_id)
        return

    async with AsyncSessionLocal() as db:
        document = await get_document_or_none(db, doc_uuid)
        if document is None:
            logger.info("Document %s missing, skip", document_id)
            return

        document.status = DocumentStatus.processing
        document.error_message = None
        await db.commit()

        started = time.perf_counter()
        try:
            logger.info("Indexing %s (%s)", document.id, document.filename)
            chunk_count = await index_document(db, document)
            document.status = DocumentStatus.ready
            document.error_message = None
            await db.commit()
            logger.info(
                "Document %s ready, chunks=%s, %.1fs",
                document.id,
                chunk_count,
                time.perf_counter() - started,
            )
        except Exception as exc:
            await db.rollback()
            document = await get_document_or_none(db, doc_uuid)
            if document is not None:
                document.status = DocumentStatus.failed
                document.error_message = str(exc)[:2000]
                await db.commit()
            logger.exception(
                "Failed to index %s after %.1fs", document_id, time.perf_counter() - started
            )


REQUEUE_EVERY_EMPTY_POLLS = 12  # ~1 min of empty 5s BRPOPs


async def run_worker() -> None:
    logger.info("Indexer worker started")
    await requeue_stale_documents()
    empty_polls = 0
    while True:
        document_id = await dequeue_document_indexing(timeout_seconds=5)
        if document_id is None:
            # Upload may have failed to enqueue during a brief Redis outage; the
            # startup sweep alone would never see it again.
            empty_polls += 1
            if empty_polls >= REQUEUE_EVERY_EMPTY_POLLS:
                empty_polls = 0
                await requeue_stale_documents()
            continue
        empty_polls = 0
        try:
            await process_document(document_id)
        except Exception:
            # A failure outside process_document's own handler (e.g. its
            # initial commit) must not kill the worker loop.
            logger.exception("Failed to process document %s", document_id)


def main() -> None:
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()

import logging
import time
import uuid
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.core.config import settings
from app.db.session import AsyncSessionLocal, engine
from app.models.document import Document
from app.models.document_index_status import DocumentIndexStatus
from app.models.enums import DocumentStatus
from app.services.cache import bump_index_version
from app.services.indexing import get_document_or_none, index_document

logger = logging.getLogger("indexer")


async def _try_advisory_lock(document_id: uuid.UUID) -> Optional[AsyncConnection]:
    """Take the per-document session lock on a dedicated connection.

    Session-level locks outlive the commits the indexing session makes, but they
    are bound to a connection, so the lock needs its own connection that stays
    checked out for the whole run.
    """
    conn = await engine.connect()
    acquired = False
    try:
        acquired = bool(
            await conn.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:doc_id))"),
                {"doc_id": str(document_id)},
            )
        )
        await conn.commit()
    except BaseException:
        if acquired:
            # The lock lives in the PG session; a pooled connection keeps that
            # session, so it must be terminated, not just returned to the pool.
            with suppress(Exception):
                await conn.execute(
                    text("SELECT pg_advisory_unlock(hashtext(:doc_id))"),
                    {"doc_id": str(document_id)},
                )
                await conn.commit()
            await conn.invalidate()
        await conn.close()
        raise
    if not acquired:
        await conn.close()
        return None
    return conn


async def lock_document_for_delete(document_id: uuid.UUID) -> AsyncConnection:
    """Wait until no indexing run owns the document, then take the lock.

    Used by document deletion: the lock is held until the DB row is gone, so an
    indexing run started earlier cannot write chunks after the vectors are deleted.
    """
    conn = await engine.connect()
    acquired = False
    try:
        acquired = bool(
            await conn.scalar(
                text("SELECT pg_advisory_lock(hashtext(:doc_id))"),
                {"doc_id": str(document_id)},
            )
        )
        await conn.commit()
    except BaseException:
        if acquired:
            with suppress(Exception):
                await conn.execute(
                    text("SELECT pg_advisory_unlock(hashtext(:doc_id))"),
                    {"doc_id": str(document_id)},
                )
                await conn.commit()
            await conn.invalidate()
        await conn.close()
        raise
    return conn


async def _release_advisory_lock(conn: AsyncConnection, document_id: uuid.UUID) -> None:
    try:
        await conn.execute(
            text("SELECT pg_advisory_unlock(hashtext(:doc_id))"),
            {"doc_id": str(document_id)},
        )
        await conn.commit()
    except Exception:
        # Unlock failed: drop the whole PG session so the lock cannot stay
        # held by a connection sitting in the pool.
        logger.exception("Failed to release advisory lock for %s", document_id)
        await conn.invalidate()
    finally:
        await conn.close()


release_document_lock = _release_advisory_lock


async def _has_current_index(db: AsyncSession, document_id: uuid.UUID) -> bool:
    result = await db.execute(
        select(DocumentIndexStatus.id)
        .where(
            DocumentIndexStatus.document_id == document_id,
            DocumentIndexStatus.is_current.is_(True),
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def requeue_stale_async() -> int:
    """Re-enqueue documents whose worker died before finishing."""
    from app.workers.celery_app import process_document_task

    now = datetime.now(timezone.utc)
    pending_cutoff = now - timedelta(seconds=settings.requeue_pending_after_seconds)
    processing_cutoff = now - timedelta(seconds=settings.requeue_processing_after_seconds)
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(Document.id).where(
                or_(
                    and_(
                        Document.status == DocumentStatus.pending,
                        Document.updated_at < pending_cutoff,
                    ),
                    and_(
                        Document.status == DocumentStatus.processing,
                        Document.updated_at < processing_cutoff,
                    ),
                )
            )
        )
        document_ids = list(result.scalars().all())

    requeued = 0
    for document_id in document_ids:
        try:
            process_document_task.delay(str(document_id))
        except Exception:
            logger.warning("Failed to enqueue stale document %s", document_id, exc_info=True)
        else:
            requeued += 1

    logger.info("Requeued %s stale documents", requeued)
    return requeued


async def _index_and_mark(db: AsyncSession, document: Document, doc_uuid: uuid.UUID) -> None:
    # A ready document with a live index keeps that index when a reindex fails:
    # the rollback in index_document restores the old vectors, so marking the
    # document failed would hide a working document.
    had_working_index = document.status == DocumentStatus.ready and await _has_current_index(
        db, document.id
    )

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
        await bump_index_version()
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
            document.status = DocumentStatus.ready if had_working_index else DocumentStatus.failed
            document.error_message = str(exc)[:2000]
            await db.commit()
        logger.exception("Failed to index %s after %.1fs", doc_uuid, time.perf_counter() - started)
        raise


async def process_document_async(document_id: str, *, force: bool = False) -> None:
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

        lock = await _try_advisory_lock(document.id)
        if lock is None:
            # Another worker owns this document; leave the row untouched.
            logger.info("Document %s is locked by another worker, skip", document_id)
            return
        try:
            # Re-read under the lock: another worker may have finished between
            # the SELECT above and the lock.
            await db.refresh(document)
            if document.status == DocumentStatus.ready and not force:
                # A duplicate task (beat requeue while the first one was still
                # queued) must not re-index a finished document.
                logger.info("Document %s already indexed, skip", document_id)
                return
            await _index_and_mark(db, document, doc_uuid)
        finally:
            await _release_advisory_lock(lock, document.id)

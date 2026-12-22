import asyncio
import hashlib
import logging
import tempfile
import uuid
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_admin, get_current_user, rate_limit_document_upload
from app.core.config import settings
from app.db.session import get_db
from app.models.chat import Chat, Message
from app.models.citation import Citation
from app.models.document import Document
from app.models.enums import DocumentStatus, UserRole
from app.models.user import User
from app.schemas.document import (
    DocumentDownloadResponse,
    DocumentListResponse,
    DocumentRead,
    DocumentUpdate,
    DocumentUploadResponse,
)
from app.services import minio_storage, qdrant_store
from app.services.cache import bump_index_version
from app.workers.celery_app import process_document_task
from app.workers.indexer import lock_document_for_delete, release_document_lock

router = APIRouter(prefix="/documents", tags=["documents"])

logger = logging.getLogger(__name__)

ALLOWED_CONTENT_TYPES = {
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "text/plain",
}
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
UPLOAD_CHUNK_BYTES = 1024 * 1024
VECTOR_CLEANUP_ATTEMPTS = 3
VECTOR_CLEANUP_RETRY_SECONDS = 0.2


async def _delete_orphaned_upload(storage_key: str) -> None:
    try:
        await asyncio.to_thread(minio_storage.delete_file, storage_key)
    except Exception:
        logger.warning("Failed to delete orphaned upload %s", storage_key, exc_info=True)


@router.post(
    "",
    response_model=DocumentUploadResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def upload_document(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(rate_limit_document_upload),
) -> DocumentUploadResponse:
    mime_type = (file.content_type or "application/octet-stream").split(";", 1)[0].strip().lower()
    if mime_type not in ALLOWED_CONTENT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported content type: {mime_type}",
        )

    # Spool small uploads in memory and larger ones on disk: a 20 MB file must
    # not sit fully in the API process memory while it is hashed and uploaded.
    with tempfile.SpooledTemporaryFile(max_size=UPLOAD_CHUNK_BYTES) as spooled:
        hasher = hashlib.sha256()
        size = 0
        while size <= MAX_UPLOAD_BYTES:
            chunk = await file.read(min(UPLOAD_CHUNK_BYTES, MAX_UPLOAD_BYTES + 1 - size))
            if not chunk:
                break
            spooled.write(chunk)
            hasher.update(chunk)
            size += len(chunk)
        if size == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Empty file",
            )
        if size > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="File too large (max 20MB)",
            )

        file_hash = hasher.hexdigest()
        existing = await db.execute(select(Document).where(Document.file_hash == file_hash))
        if existing.scalar_one_or_none() is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Document with the same content already exists",
            )

        document_id = uuid.uuid4()
        filename = (file.filename or "document").replace("\\", "/").rsplit("/", 1)[
            -1
        ].strip() or "document"
        if "\x00" in filename or any(ord(ch) < 32 for ch in filename):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid filename",
            )
        if len(filename) > 500:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Filename too long (max 500 characters)",
            )
        storage_key = f"{document_id}/{filename}"

        spooled.seek(0)
        try:
            await asyncio.to_thread(
                minio_storage.upload_file,
                storage_key=storage_key,
                data=spooled,
                length=size,
                content_type=mime_type,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Failed to store file: {exc.__class__.__name__}",
            ) from exc

    document = Document(
        id=document_id,
        filename=filename,
        storage_key=storage_key,
        file_hash=file_hash,
        size_bytes=size,
        mime_type=mime_type,
        status=DocumentStatus.pending,
        uploaded_by=admin.id,
    )
    db.add(document)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        await _delete_orphaned_upload(storage_key)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Document with the same content already exists",
        ) from None
    except SQLAlchemyError as exc:
        await db.rollback()
        await _delete_orphaned_upload(storage_key)
        logger.warning("Failed to persist document %s", document_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to store document metadata",
        ) from exc
    await db.refresh(document)

    try:
        process_document_task.delay(str(document.id))
    except Exception:
        # The document stays pending; the beat requeue task picks it up later.
        logger.warning("Failed to enqueue document %s for indexing", document.id, exc_info=True)

    return DocumentUploadResponse(id=document.id, status=document.status)


@router.get("", response_model=DocumentListResponse)
async def list_documents(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status_filter: Optional[DocumentStatus] = Query(None, alias="status"),
    doc_type: Optional[str] = Query(None),
    doc_date: Optional[date] = Query(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
) -> DocumentListResponse:
    filters = []
    if status_filter is not None:
        filters.append(Document.status == status_filter)
    if doc_type is not None:
        filters.append(Document.doc_type == doc_type)
    if doc_date is not None:
        filters.append(Document.doc_date == doc_date)

    total_result = await db.execute(select(func.count()).select_from(Document).where(*filters))
    total = int(total_result.scalar_one())

    result = await db.execute(
        select(Document)
        .where(*filters)
        .order_by(Document.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    items = list(result.scalars().all())

    return DocumentListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


async def user_can_download(
    db: AsyncSession, *, user_id: uuid.UUID, document_id: uuid.UUID
) -> bool:
    result = await db.execute(
        select(Citation.id)
        .join(Message, Citation.message_id == Message.id)
        .join(Chat, Message.chat_id == Chat.id)
        .where(Citation.document_id == document_id, Chat.user_id == user_id)
        .limit(1)
    )
    return result.first() is not None


@router.get("/{document_id}/download", response_model=DocumentDownloadResponse)
async def download_document(
    document_id: uuid.UUID,
    response: Response,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> DocumentDownloadResponse:
    document = await db.get(Document, document_id)
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    if user.role != UserRole.admin and not await user_can_download(
        db, user_id=user.id, document_id=document_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Document is not available for download",
        )
    url = await asyncio.to_thread(
        minio_storage.presigned_get_url,
        document.storage_key,
        settings.download_url_expire_minutes,
    )
    # The URL is a short-lived bearer capability; never let a proxy cache the JSON.
    response.headers["Cache-Control"] = "private, no-store"
    return DocumentDownloadResponse(url=url, expires_in=settings.download_url_expire_minutes * 60)


@router.get("/{document_id}", response_model=DocumentRead)
async def get_document(
    document_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
) -> Document:
    result = await db.execute(select(Document).where(Document.id == document_id))
    document = result.scalar_one_or_none()
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    return document


@router.patch("/{document_id}", response_model=DocumentRead)
async def update_document(
    document_id: uuid.UUID,
    body: DocumentUpdate,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
) -> Document:
    result = await db.execute(select(Document).where(Document.id == document_id))
    document = result.scalar_one_or_none()
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")

    updates = body.model_dump(exclude_unset=True)
    for field, value in updates.items():
        setattr(document, field, value)

    await db.commit()
    await db.refresh(document)
    return document


@router.delete("/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(
    document_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
) -> None:
    result = await db.execute(select(Document).where(Document.id == document_id))
    document = result.scalar_one_or_none()
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")

    storage_key = document.storage_key
    lock = await lock_document_for_delete(document_id)
    try:
        # Re-read under the lock: another request may have deleted the row or
        # the indexer may have been running between the SELECT and the lock.
        result = await db.execute(select(Document).where(Document.id == document_id))
        document = result.scalar_one_or_none()
        if document is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")

        await db.delete(document)
        await db.commit()
        await bump_index_version()
    finally:
        await release_document_lock(lock, document_id)

    await _cleanup_deleted_document(document_id, storage_key)


async def _cleanup_deleted_document(document_id: uuid.UUID, storage_key: str) -> None:
    # The row is committed as deleted, so a vector or file cleanup failure must not
    # turn the delete into an error: retry vectors briefly and log what is left.
    for attempt in range(1, VECTOR_CLEANUP_ATTEMPTS + 1):
        try:
            await qdrant_store.delete_by_document_id(document_id)
            break
        except Exception:
            if attempt == VECTOR_CLEANUP_ATTEMPTS:
                logger.error(
                    "Failed to delete vectors for document %s after %s attempts; "
                    "orphan vectors remain",
                    document_id,
                    attempt,
                    exc_info=True,
                )
            else:
                await asyncio.sleep(VECTOR_CLEANUP_RETRY_SECONDS)
    for attempt in range(1, VECTOR_CLEANUP_ATTEMPTS + 1):
        try:
            await asyncio.to_thread(minio_storage.delete_file, storage_key)
            break
        except Exception:
            if attempt == VECTOR_CLEANUP_ATTEMPTS:
                logger.error(
                    "Failed to delete file for document %s after %s attempts; orphan file remains",
                    document_id,
                    attempt,
                    exc_info=True,
                )
            else:
                await asyncio.sleep(VECTOR_CLEANUP_RETRY_SECONDS)

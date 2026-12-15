import asyncio
import hashlib
import logging
import uuid
from datetime import date
from io import BytesIO
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_admin, rate_limit_document_upload
from app.db.session import get_db
from app.models.document import Document
from app.models.enums import DocumentStatus
from app.models.user import User
from app.schemas.document import (
    DocumentListResponse,
    DocumentRead,
    DocumentUpdate,
    DocumentUploadResponse,
)
from app.services import minio_storage, qdrant_store
from app.services.queue import enqueue_document_indexing

router = APIRouter(prefix="/documents", tags=["documents"])

logger = logging.getLogger(__name__)

ALLOWED_CONTENT_TYPES = {
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "text/plain",
}
MAX_UPLOAD_BYTES = 20 * 1024 * 1024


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
    mime_type = file.content_type or "application/octet-stream"
    if mime_type not in ALLOWED_CONTENT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported content type: {mime_type}",
        )

    raw = await file.read(MAX_UPLOAD_BYTES + 1)
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Empty file",
        )
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File too large (max 20MB)",
        )

    file_hash = hashlib.sha256(raw).hexdigest()
    existing = await db.execute(select(Document).where(Document.file_hash == file_hash))
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Document with the same content already exists",
        )

    document_id = uuid.uuid4()
    filename = file.filename or "document"
    storage_key = f"{document_id}/{filename}"

    try:
        await asyncio.to_thread(
            minio_storage.upload_file,
            storage_key=storage_key,
            data=BytesIO(raw),
            length=len(raw),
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
        size_bytes=len(raw),
        mime_type=mime_type,
        status=DocumentStatus.pending,
        uploaded_by=admin.id,
    )
    db.add(document)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        try:
            await asyncio.to_thread(minio_storage.delete_file, storage_key)
        except Exception:
            logger.warning("Failed to delete orphaned upload %s", storage_key, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Document with the same content already exists",
        ) from None
    await db.refresh(document)

    try:
        await enqueue_document_indexing(str(document.id))
    except Exception:
        # The document stays pending; the worker requeues it on its next start.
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
    try:
        await qdrant_store.delete_by_document_id(document_id)
    except Exception as exc:
        logger.warning("Failed to delete vectors for document %s", document_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to delete document vectors, retry",
        ) from exc

    await db.delete(document)
    await db.commit()

    try:
        await asyncio.to_thread(minio_storage.delete_file, storage_key)
    except Exception:
        logger.warning("Failed to delete file for document %s", document_id, exc_info=True)

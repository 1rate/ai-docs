import logging
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.api.deps import get_current_admin
from app.core.config import settings
from app.db.session import get_db
from app.models.chat import Chat, Message
from app.models.document import Document
from app.models.document_index_status import DocumentIndexStatus
from app.models.enums import DocumentStatus, MessageRole, UserRole
from app.models.user import User
from app.schemas.admin import (
    AdminCosts,
    AdminIndexStatus,
    AdminStats,
    AdminUserUpdate,
    CostBucket,
    IndexStatusItem,
    ReindexRequest,
    ReindexResponse,
    UserListResponse,
)
from app.schemas.user import UserRead
from app.services import qdrant_store
from app.workers.celery_app import reindex_documents_task

router = APIRouter(prefix="/admin", tags=["admin"])

logger = logging.getLogger(__name__)


@router.get("/users", response_model=UserListResponse)
async def list_users(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
) -> UserListResponse:
    filters = []
    if search and search.strip():
        term = search.strip()
        # autoescape: literal % and _ in the search must not act as wildcards.
        filters.append(
            or_(
                User.email.icontains(term, autoescape=True),
                User.first_name.icontains(term, autoescape=True),
                User.last_name.icontains(term, autoescape=True),
            )
        )

    total_result = await db.execute(select(func.count()).select_from(User).where(*filters))
    total = int(total_result.scalar_one())

    result = await db.execute(
        select(User)
        .where(*filters)
        .order_by(User.email)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    items = [UserRead.model_validate(user) for user in result.scalars().all()]
    return UserListResponse(items=items, total=total, page=page, page_size=page_size)


@router.patch("/users/{user_id}", response_model=UserRead)
async def update_user(
    user_id: uuid.UUID,
    body: AdminUserUpdate,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
) -> UserRead:
    result = await db.execute(select(User).where(User.id == user_id))
    target = result.scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    # The schema rejects explicit null, so every set field is a real update.
    updates = body.model_dump(exclude_unset=True)
    admins = (
        (
            await db.execute(
                select(User)
                .where(User.role == UserRole.admin, User.is_active.is_(True))
                .order_by(User.id)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    target_loses_admin = target.role == UserRole.admin and (
        updates.get("role", target.role) != UserRole.admin
        or updates.get("is_active", target.is_active) is False
    )
    if target_loses_admin and len([user for user in admins if user.id != target.id]) == 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot remove the last active administrator",
        )

    for field, value in updates.items():
        setattr(target, field, value)
    await db.commit()
    await db.refresh(target)
    return UserRead.model_validate(target)


@router.get("/stats", response_model=AdminStats)
async def get_stats(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
) -> AdminStats:
    status_rows = (
        await db.execute(select(Document.status, func.count()).group_by(Document.status))
    ).all()
    documents_by_status = {item.value: 0 for item in DocumentStatus}
    for status_value, count in status_rows:
        key = getattr(status_value, "value", status_value)
        documents_by_status[str(key)] = int(count)

    chunks = int(
        (await db.execute(select(func.coalesce(func.sum(Document.chunk_count), 0)))).scalar_one()
    )
    chats = int((await db.execute(select(func.count()).select_from(Chat))).scalar_one())
    messages = int((await db.execute(select(func.count()).select_from(Message))).scalar_one())
    active_users = int(
        (
            await db.execute(select(func.count()).select_from(User).where(User.is_active.is_(True)))
        ).scalar_one()
    )

    return AdminStats(
        documents_by_status=documents_by_status,
        chunks=chunks,
        chats=chats,
        messages=messages,
        active_users=active_users,
    )


@router.get("/stats/costs", response_model=AdminCosts)
async def get_costs(
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
) -> AdminCosts:
    today = datetime.now(timezone.utc).date()
    if date_to is None:
        date_to = today
    if date_from is None:
        date_from = date_to - timedelta(days=29)
    if date_from > date_to:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="date_from must be on or before date_to",
        )

    period_start = datetime.combine(date_from, time.min, tzinfo=timezone.utc)
    period_end = datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=timezone.utc)
    period_filters = [
        Message.created_at >= period_start,
        Message.created_at < period_end,
        Message.role == MessageRole.assistant,
    ]
    paid_filters = [*period_filters, Message.cost.is_not(None)]

    model_key = func.coalesce(func.nullif(Message.model_name, ""), "unknown")
    model_rows = (
        await db.execute(
            select(
                model_key,
                Message.cost_currency,
                func.sum(Message.cost),
                func.count(Message.id),
            )
            .where(*paid_filters)
            .group_by(model_key, Message.cost_currency)
            .order_by(func.sum(Message.cost).desc())
        )
    ).all()

    # Postgres date(timestamptz) uses the session time zone; the period bounds above
    # are UTC, so bucket the day explicitly in UTC too.
    day_key = func.date(func.timezone("UTC", Message.created_at))
    day_rows = (
        await db.execute(
            select(
                day_key,
                Message.cost_currency,
                func.sum(Message.cost),
                func.count(Message.id),
            )
            .where(*paid_filters)
            .group_by(day_key, Message.cost_currency)
            .order_by(day_key)
        )
    ).all()

    user_rows = (
        await db.execute(
            select(
                Chat.user_id,
                Message.cost_currency,
                func.sum(Message.cost),
                func.count(Message.id),
            )
            .join(Chat, Chat.id == Message.chat_id)
            .where(*paid_filters)
            .group_by(Chat.user_id, Message.cost_currency)
            .order_by(func.sum(Message.cost).desc())
        )
    ).all()

    without_cost = int(
        (
            await db.execute(
                select(func.count())
                .select_from(Message)
                .where(*period_filters, Message.cost.is_(None))
            )
        ).scalar_one()
    )

    return AdminCosts(
        by_model=[
            CostBucket(
                key=str(key),
                currency=currency,
                total=Decimal(total),
                messages=int(count),
            )
            for key, currency, total, count in model_rows
        ],
        by_day=[
            CostBucket(
                key=str(day),
                currency=currency,
                total=Decimal(total),
                messages=int(count),
            )
            for day, currency, total, count in day_rows
        ],
        by_user=[
            CostBucket(
                key=str(user_id),
                currency=currency,
                total=Decimal(total),
                messages=int(count),
            )
            for user_id, currency, total, count in user_rows
        ],
        without_cost=without_cost,
    )


@router.get("/index/status", response_model=AdminIndexStatus)
async def get_index_status(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
) -> AdminIndexStatus:
    current_status = aliased(DocumentIndexStatus)
    rows = (
        await db.execute(
            select(Document, current_status)
            .outerjoin(
                current_status,
                and_(
                    current_status.document_id == Document.id,
                    current_status.is_current.is_(True),
                ),
            )
            .order_by(Document.filename, Document.id)
        )
    ).all()

    items: list[IndexStatusItem] = []
    for document, current in rows:
        is_stale = (
            current is None
            or current.embedding_model != settings.embedding_model
            or current.sparse_model != settings.sparse_model
            or current.qdrant_collection != settings.qdrant_collection
        )
        if not is_stale:
            continue
        items.append(
            IndexStatusItem(
                document_id=document.id,
                filename=document.filename,
                status=document.status,
                embedding_model=current.embedding_model if current is not None else None,
                sparse_model=current.sparse_model if current is not None else None,
                qdrant_collection=current.qdrant_collection if current is not None else None,
                chunk_count=current.chunk_count if current is not None else 0,
                indexed_at=current.indexed_at if current is not None else None,
                error_message=document.error_message,
            )
        )

    try:
        collection_problem = await qdrant_store.collection_schema_problem()
    except Exception:
        logger.warning("Could not verify Qdrant collection schema", exc_info=True)
        collection_problem = "could not verify collection schema"

    return AdminIndexStatus(
        current_model=settings.embedding_model,
        current_sparse_model=settings.sparse_model,
        current_collection=settings.qdrant_collection,
        collection_problem=collection_problem,
        items=items,
        total=len(items),
    )


@router.post("/reindex", response_model=ReindexResponse, status_code=status.HTTP_202_ACCEPTED)
async def reindex_documents(
    body: ReindexRequest,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(get_current_admin),
) -> ReindexResponse:
    if body.target_model is not None and body.target_model != settings.embedding_model:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="target_model is not the configured embedding model",
        )

    result = await db.execute(select(Document.id).where(Document.id.in_(body.document_ids)))
    existing = set(result.scalars().all())
    missing = [str(document_id) for document_id in body.document_ids if document_id not in existing]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"missing_document_ids": missing},
        )

    try:
        # One publish: either every id is queued or nothing is scheduled and the client
        # gets 503, instead of a partial batch that looks failed.
        reindex_documents_task.delay([str(document_id) for document_id in body.document_ids])
    except Exception as exc:
        logger.warning("Failed to enqueue reindex tasks", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Indexing queue unavailable",
        ) from exc

    return ReindexResponse(scheduled=list(body.document_ids))

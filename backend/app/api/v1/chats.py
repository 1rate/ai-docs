import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import get_current_user, rate_limit_chat_messages
from app.core.config import settings
from app.db.session import get_db
from app.models.chat import Chat, Message
from app.models.citation import Citation
from app.models.enums import MessageRole
from app.models.user import User
from app.schemas.chat import ChatCreate, ChatListResponse, ChatRead, ChatUpdate
from app.schemas.message import MessageCreate, MessageListResponse
from app.services.llm import LlmCompletionError
from app.services.rag import stream_answer_events

router = APIRouter(prefix="/chats", tags=["chats"])

VARIANT_ALLOCATION_ATTEMPTS = 5
VARIANT_UNIQUE_CONSTRAINT = "uq_messages_parent_variant"


def _is_variant_conflict(exc: IntegrityError) -> bool:
    current: object = exc
    for _ in range(3):
        orig = getattr(current, "orig", None)
        if orig is None:
            break
        if getattr(orig, "constraint_name", None) == VARIANT_UNIQUE_CONSTRAINT:
            return True
        current = orig
    return VARIANT_UNIQUE_CONSTRAINT in str(exc)


async def _get_owned_chat(
    db: AsyncSession,
    *,
    chat_id: uuid.UUID,
    user_id: uuid.UUID,
) -> Chat:
    result = await db.execute(select(Chat).where(Chat.id == chat_id, Chat.user_id == user_id))
    chat = result.scalar_one_or_none()
    if chat is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat not found")
    return chat


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


@router.post("", response_model=ChatRead, status_code=status.HTTP_201_CREATED)
async def create_chat(
    body: ChatCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Chat:
    title = body.title.strip() if body.title else None
    chat = Chat(user_id=user.id, title=title or None)
    db.add(chat)
    await db.commit()
    await db.refresh(chat)
    return chat


@router.get("", response_model=ChatListResponse)
async def list_chats(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    archived: Optional[bool] = Query(None),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ChatListResponse:
    filters = [Chat.user_id == user.id]
    if archived is not None:
        filters.append(Chat.is_archived.is_(archived))

    total_result = await db.execute(select(func.count()).select_from(Chat).where(*filters))
    total = int(total_result.scalar_one())

    result = await db.execute(
        select(Chat)
        .where(*filters)
        .order_by(Chat.last_message_at.desc().nullslast(), Chat.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    items = list(result.scalars().all())

    return ChatListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/{chat_id}", response_model=ChatRead)
async def get_chat(
    chat_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Chat:
    return await _get_owned_chat(db, chat_id=chat_id, user_id=user.id)


@router.patch("/{chat_id}", response_model=ChatRead)
async def update_chat(
    chat_id: uuid.UUID,
    body: ChatUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Chat:
    chat = await _get_owned_chat(db, chat_id=chat_id, user_id=user.id)
    updates = body.model_dump(exclude_unset=True)
    if "title" in updates and updates["title"] is not None:
        updates["title"] = updates["title"].strip() or None
    for field, value in updates.items():
        setattr(chat, field, value)
    await db.commit()
    await db.refresh(chat)
    return chat


@router.delete("/{chat_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_chat(
    chat_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    chat = await _get_owned_chat(db, chat_id=chat_id, user_id=user.id)
    await db.delete(chat)
    await db.commit()


@router.get("/{chat_id}/messages", response_model=MessageListResponse)
async def list_messages(
    chat_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> MessageListResponse:
    await _get_owned_chat(db, chat_id=chat_id, user_id=user.id)
    total_result = await db.execute(
        select(func.count()).select_from(Message).where(Message.chat_id == chat_id)
    )
    total = int(total_result.scalar_one())

    result = await db.execute(
        select(Message)
        .where(Message.chat_id == chat_id)
        .options(selectinload(Message.citations).selectinload(Citation.chunk))
        .order_by(Message.created_at.desc(), Message.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    # Newest page in descending order over the wire, ascending in the payload.
    items = list(result.scalars().unique().all())
    items.reverse()
    return MessageListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


def _require_llm_configured() -> None:
    if not settings.llm_api_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="LLM is not configured: set LLM_API_KEY",
        )


async def _stream_chat_answer(
    db: AsyncSession,
    *,
    chat: Chat,
    user_message: Message,
    variant_index: int,
    exclude_parent_message_id: Optional[uuid.UUID] = None,
) -> StreamingResponse:
    user_message_id = user_message.id
    question = user_message.content
    # Read before the generator starts: a rollback inside the generator expires
    # ORM objects, and reading chat.id then would need a sync lazy load.
    chat_id = chat.id

    async def event_stream() -> AsyncIterator[str]:
        citation_position = 0
        current_variant_index = variant_index
        try:
            async for kind, data in stream_answer_events(
                db,
                chat_id=chat.id,
                question=question,
                exclude_parent_message_id=exclude_parent_message_id,
            ):
                if kind == "token":
                    yield _sse("token", {"content": data})
                    continue
                if kind == "citation":
                    citation = data
                    yield _sse(
                        "citation",
                        {
                            "chunk_id": str(citation.chunk_id),
                            "document_id": str(citation.document_id),
                            "source_text": citation.source_text,
                            "relevance_score": citation.relevance_score,
                            "position": citation_position,
                            "page_number": citation.page_number,
                            "section_number": citation.section_number,
                            "section_title": citation.section_title,
                        },
                    )
                    citation_position += 1
                    continue
                if kind == "done":
                    rag = data
                    for attempt in range(VARIANT_ALLOCATION_ATTEMPTS):
                        assistant = Message(
                            chat_id=chat_id,
                            role=MessageRole.assistant,
                            content=rag.answer,
                            parent_message_id=user_message_id,
                            variant_index=current_variant_index,
                            model_name=rag.telemetry.model_name,
                            prompt_tokens=rag.telemetry.prompt_tokens,
                            completion_tokens=rag.telemetry.completion_tokens,
                            cost=rag.telemetry.cost,
                            cost_currency=rag.telemetry.cost_currency,
                            latency_ms=rag.telemetry.latency_ms,
                            langfuse_trace_id=rag.langfuse_trace_id,
                            raw_request=rag.raw_request,
                            raw_response=rag.raw_response,
                        )
                        db.add(assistant)
                        try:
                            await db.flush()
                            for position, citation in enumerate(rag.citations):
                                db.add(
                                    Citation(
                                        message_id=assistant.id,
                                        chunk_id=citation.chunk_id,
                                        document_id=citation.document_id,
                                        source_text=citation.source_text,
                                        relevance_score=citation.relevance_score,
                                        position=position,
                                    )
                                )
                            chat.last_message_at = datetime.now(timezone.utc)
                            await db.commit()
                            break
                        except IntegrityError as exc:
                            if not _is_variant_conflict(exc):
                                raise RuntimeError("Could not save assistant message") from exc
                            # Another regeneration took this variant index; re-allocate.
                            await db.rollback()
                            if attempt + 1 == VARIANT_ALLOCATION_ATTEMPTS:
                                raise RuntimeError("Could not allocate message variant") from None
                            current_variant_index = await _next_variant_index(
                                db, parent_message_id=user_message_id
                            )

                    yield _sse(
                        "done",
                        {
                            "user_message_id": str(user_message_id),
                            "message_id": str(assistant.id),
                            "telemetry": rag.telemetry.model_dump(mode="json"),
                            "langfuse_trace_id": rag.langfuse_trace_id,
                        },
                    )
        except asyncio.CancelledError:
            # Client went away: keep the user message, save no partial assistant.
            await db.rollback()
            raise
        except Exception as exc:
            await db.rollback()
            if isinstance(exc, (LlmCompletionError, RuntimeError, ValueError)):
                detail = str(exc)
            else:
                detail = f"Unexpected error: {exc.__class__.__name__}"
            yield _sse(
                "error",
                {
                    "detail": detail,
                    "user_message_id": str(user_message_id),
                },
            )

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/{chat_id}/messages")
async def create_message(
    chat_id: uuid.UUID,
    body: MessageCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(rate_limit_chat_messages),
) -> StreamingResponse:
    chat = await _get_owned_chat(db, chat_id=chat_id, user_id=user.id)
    content = body.content.strip()
    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Message content is empty",
        )
    _require_llm_configured()

    now = datetime.now(timezone.utc)
    user_message = Message(
        chat_id=chat.id,
        role=MessageRole.user,
        content=content,
    )
    db.add(user_message)
    chat.last_message_at = now
    if not chat.title:
        chat.title = content[:80]
    await db.commit()
    await db.refresh(user_message)
    return await _stream_chat_answer(
        db,
        chat=chat,
        user_message=user_message,
        variant_index=0,
    )


async def _next_variant_index(
    db: AsyncSession,
    *,
    parent_message_id: uuid.UUID,
) -> int:
    # Short transaction: lock the user row, pick the next variant, release
    # before the LLM call; the unique constraint on insert is the real guard
    # against two concurrent regenerations picking the same index.
    await db.execute(
        select(Message)
        .where(Message.id == parent_message_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    max_result = await db.execute(
        select(func.coalesce(func.max(Message.variant_index), -1)).where(
            Message.parent_message_id == parent_message_id
        )
    )
    next_variant = int(max_result.scalar_one()) + 1
    await db.commit()
    return next_variant


@router.post("/{chat_id}/messages/{message_id}/regenerate")
async def regenerate_message(
    chat_id: uuid.UUID,
    message_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(rate_limit_chat_messages),
) -> StreamingResponse:
    chat = await _get_owned_chat(db, chat_id=chat_id, user_id=user.id)
    message = await db.get(Message, message_id)
    if message is None or message.chat_id != chat.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found")
    if message.role != MessageRole.assistant:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only assistant messages can be regenerated",
        )
    if message.parent_message_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Message has no parent message",
        )
    _require_llm_configured()

    parent_id = message.parent_message_id
    next_variant = await _next_variant_index(db, parent_message_id=parent_id)
    user_message = await db.get(Message, parent_id)
    if user_message is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found")
    return await _stream_chat_answer(
        db,
        chat=chat,
        user_message=user_message,
        variant_index=next_variant,
        exclude_parent_message_id=parent_id,
    )

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models.chat import Chat
from app.models.user import User
from app.schemas.chat import ChatCreate, ChatListResponse, ChatRead, ChatUpdate

router = APIRouter(prefix="/chats", tags=["chats"])


async def _get_owned_chat(
    db: AsyncSession,
    *,
    chat_id: uuid.UUID,
    user_id: uuid.UUID,
) -> Chat:
    result = await db.execute(
        select(Chat).where(Chat.id == chat_id, Chat.user_id == user_id)
    )
    chat = result.scalar_one_or_none()
    if chat is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat not found")
    return chat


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

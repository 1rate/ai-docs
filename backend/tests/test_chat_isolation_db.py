import os
import uuid

import pytest
from app.api.v1 import chats
from app.models.chat import Chat, Message
from app.models.citation import Citation
from app.models.enums import MessageRole, UserRole
from app.models.user import User
from app.schemas.chat import ChatUpdate
from app.schemas.message import MessageCreate
from fastapi import HTTPException
from sqlalchemy import func, select

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL not set",
)


def _user(tag: str) -> User:
    return User(
        email=f"{tag}-{uuid.uuid4()}@example.com",
        first_name="Test",
        last_name="User",
        hashed_password="x",
        role=UserRole.user,
        is_active=True,
    )


@pytest.mark.asyncio
async def test_foreign_chat_404_on_real_pg_and_delete_cascades(db_session) -> None:
    # C1/C2 on the real migrated schema: user B gets 404 from every chat
    # endpoint for user A's chat (the WHERE user_id filter is executed by PG).
    owner, stranger = _user("owner"), _user("stranger")
    db_session.add_all([owner, stranger])
    await db_session.flush()

    chat = Chat(user_id=owner.id, title="owner chat")
    db_session.add(chat)
    await db_session.flush()
    message = Message(chat_id=chat.id, role=MessageRole.user, content="hi")
    db_session.add(message)
    await db_session.flush()
    db_session.add(
        Citation(
            message_id=message.id,
            chunk_id=None,
            document_id=None,
            source_text="snapshot",
            position=0,
        )
    )
    await db_session.commit()

    calls = [
        lambda: chats.get_chat(chat.id, db=db_session, user=stranger),
        lambda: chats.update_chat(chat.id, ChatUpdate(title="x"), db=db_session, user=stranger),
        lambda: chats.delete_chat(chat.id, db=db_session, user=stranger),
        lambda: chats.list_messages(chat.id, page=1, page_size=10, db=db_session, user=stranger),
        lambda: chats.create_message(
            chat.id, MessageCreate(content="hi"), db=db_session, user=stranger
        ),
    ]
    for call in calls:
        with pytest.raises(HTTPException) as exc:
            await call()
        assert exc.value.status_code == 404

    # owner can read; stranger's chat list stays empty
    assert (await chats.get_chat(chat.id, db=db_session, user=owner)).id == chat.id
    # Owner list_messages loads citations via selectinload on real PG
    # (review finding: the statement-fake citation assert echoes its fixture).
    owner_messages = await chats.list_messages(
        chat.id, page=1, page_size=10, db=db_session, user=owner
    )
    assert [m.id for m in owner_messages.items] == [message.id]
    assert [c.source_text for c in owner_messages.items[0].citations] == ["snapshot"]
    mine = await chats.list_chats(page=1, page_size=10, archived=None, db=db_session, user=stranger)
    assert mine.total == 0

    # C2 cascade on real PG: deleting the chat removes its messages.
    chat_id, message_id = chat.id, message.id
    await chats.delete_chat(chat_id, db=db_session, user=owner)
    assert (
        await db_session.execute(select(Message).where(Message.id == message_id))
    ).scalar_one_or_none() is None
    total = (await db_session.execute(select(func.count()).select_from(Message))).scalar_one()
    assert total == 0


@pytest.mark.asyncio
async def test_delete_chat_with_variants_cascades_messages_and_citations(db_session) -> None:
    owner = _user("variants")
    db_session.add(owner)
    await db_session.flush()

    chat = Chat(user_id=owner.id, title="chat with variants")
    db_session.add(chat)
    await db_session.flush()

    parent = Message(chat_id=chat.id, role=MessageRole.user, content="question")
    db_session.add(parent)
    await db_session.flush()

    chat_id = chat.id
    for variant_index in range(3):
        variant = Message(
            chat_id=chat.id,
            role=MessageRole.assistant,
            content=f"answer {variant_index}",
            parent_message_id=parent.id,
            variant_index=variant_index,
        )
        db_session.add(variant)
        await db_session.flush()
        db_session.add(
            Citation(
                message_id=variant.id,
                chunk_id=None,
                document_id=None,
                source_text=f"source {variant_index}",
                position=0,
            )
        )
    await db_session.commit()

    await chats.delete_chat(chat_id, db=db_session, user=owner)

    messages = (
        await db_session.execute(
            select(func.count()).select_from(Message).where(Message.chat_id == chat_id)
        )
    ).scalar_one()
    assert messages == 0
    citations = (await db_session.execute(select(func.count()).select_from(Citation))).scalar_one()
    assert citations == 0

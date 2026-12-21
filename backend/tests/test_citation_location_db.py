import os
import uuid

import pytest
import pytest_asyncio
from app.api.v1 import chats
from app.models import Chat, Citation, Document, DocumentChunk, Message, User
from app.models.enums import DocumentStatus, MessageRole, UserRole
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tests.conftest import truncate_tables

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL is not set")


@pytest_asyncio.fixture
async def session_factory():
    """Requires a migrated database (`alembic upgrade head`); only data is truncated."""
    engine = create_async_engine(TEST_DATABASE_URL)

    async with engine.connect() as conn:
        migrated = (await conn.execute(text("SELECT to_regclass('public.documents')"))).scalar()
    if migrated is None:
        await engine.dispose()
        pytest.skip("TEST_DATABASE_URL is not migrated; run alembic upgrade head")

    await truncate_tables(engine)
    try:
        yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        await truncate_tables(engine)
        await engine.dispose()


@pytest.mark.asyncio
async def test_list_messages_returns_citation_location(session_factory) -> None:
    async with session_factory() as session:
        user = User(
            id=uuid.uuid4(),
            email="loc@example.com",
            first_name="Loc",
            last_name="Test",
            hashed_password="x",
            role=UserRole.user,
        )
        document = Document(
            id=uuid.uuid4(),
            filename="doc.pdf",
            storage_key="k/doc.pdf",
            file_hash=uuid.uuid4().hex,
            size_bytes=10,
            mime_type="application/pdf",
            status=DocumentStatus.ready,
            uploaded_by=user.id,
        )
        chunk_id = uuid.uuid4()
        chunk = DocumentChunk(
            id=chunk_id,
            document_id=document.id,
            chunk_index=0,
            content="текст чанка",
            content_hash=uuid.uuid4().hex,
            page_number=2,
            section_number="12",
            section_title="Оплата труда",
            qdrant_point_id=chunk_id,
            embedding_model="test",
        )
        session.add_all([user, document, chunk])
        await session.flush()
        chat = Chat(user_id=user.id, title="chat")
        session.add(chat)
        await session.flush()
        parent = Message(
            chat_id=chat.id,
            role=MessageRole.user,
            content="вопрос",
        )
        session.add(parent)
        await session.flush()
        message = Message(
            chat_id=chat.id,
            role=MessageRole.assistant,
            content="ответ",
            parent_message_id=parent.id,
            variant_index=0,
        )
        session.add(message)
        await session.flush()
        session.add(
            Citation(
                message_id=message.id,
                chunk_id=chunk.id,
                document_id=document.id,
                source_text="цитата",
                position=0,
            )
        )
        await session.commit()
        chat_id = chat.id
        user_id = user.id

    async with session_factory() as session:
        user = await session.get(User, user_id)
        response = await chats.list_messages(chat_id, page=1, page_size=50, db=session, user=user)
        assistant = next(item for item in response.items if item.role == MessageRole.assistant)
        (citation,) = assistant.citations
        assert citation.page_number == 2
        assert citation.section_number == "12"
        assert citation.section_title == "Оплата труда"

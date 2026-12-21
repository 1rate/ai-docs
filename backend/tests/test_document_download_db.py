import os
import uuid

import pytest
import pytest_asyncio
from app.api.v1 import documents
from app.db.base import Base
from app.models import Chat, Citation, Document, Message, User
from app.models.enums import DocumentStatus, MessageRole, UserRole
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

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

    async def truncate_all() -> None:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS citext"))
            tables = ", ".join(f'"{table.name}"' for table in Base.metadata.sorted_tables)
            await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))

    await truncate_all()
    try:
        yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        await truncate_all()
        await engine.dispose()


@pytest.mark.asyncio
async def test_user_can_download_only_with_citation_and_after_document_delete(
    session_factory,
) -> None:
    async with session_factory() as session:
        user1 = User(
            email=f"{uuid.uuid4()}@example.com",
            first_name="One",
            last_name="User",
            hashed_password="x",
            role=UserRole.user,
        )
        user2 = User(
            email=f"{uuid.uuid4()}@example.com",
            first_name="Two",
            last_name="User",
            hashed_password="x",
            role=UserRole.user,
        )
        session.add_all([user1, user2])
        await session.flush()

        document = Document(
            filename="file.pdf",
            storage_key="k/file.pdf",
            file_hash=uuid.uuid4().hex,
            size_bytes=1,
            mime_type="application/pdf",
            status=DocumentStatus.ready,
            uploaded_by=user1.id,
        )
        session.add(document)
        await session.flush()

        chat = Chat(user_id=user1.id, title="chat")
        session.add(chat)
        await session.flush()

        message = Message(chat_id=chat.id, role=MessageRole.user, content="hi")
        session.add(message)
        await session.flush()

        citation = Citation(
            message_id=message.id,
            document_id=document.id,
            source_text="cited text",
            position=0,
        )
        session.add(citation)
        await session.commit()

        user1_id, user2_id, document_id, citation_id = (
            user1.id,
            user2.id,
            document.id,
            citation.id,
        )

    async with session_factory() as session:
        assert await documents.user_can_download(session, user_id=user1_id, document_id=document_id)
        assert not await documents.user_can_download(
            session, user_id=user2_id, document_id=document_id
        )

        await session.execute(text("DELETE FROM documents WHERE id = :id"), {"id": document_id})
        await session.commit()

        stored = (
            await session.execute(select(Citation).where(Citation.id == citation_id))
        ).scalar_one()
        assert stored.document_id is None
        assert stored.chunk_id is None
        assert not await documents.user_can_download(
            session, user_id=user1_id, document_id=document_id
        )

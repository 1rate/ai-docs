import os
import uuid

import pytest
import pytest_asyncio
from app.api.v1 import documents
from app.db.base import Base
from app.models import Chat, Citation, Document, DocumentChunk, Message, User
from app.models.enums import DocumentStatus, MessageRole, UserRole
from app.schemas.message import CitationRead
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
async def test_delete_document_keeps_citation_with_null_references(
    session_factory, monkeypatch
) -> None:
    async def fake_qdrant(_document_id):
        return None

    def fake_minio(_storage_key):
        return None

    async def fake_lock(_document_id):
        return object()

    async def fake_release(_lock, _document_id):
        return None

    monkeypatch.setattr(documents, "lock_document_for_delete", fake_lock)
    monkeypatch.setattr(documents, "release_document_lock", fake_release)
    monkeypatch.setattr(documents.qdrant_store, "delete_by_document_id", fake_qdrant)
    monkeypatch.setattr(documents.minio_storage, "delete_file", fake_minio)

    async with session_factory() as session:
        user = User(
            email=f"{uuid.uuid4()}@example.com",
            first_name="Test",
            last_name="User",
            hashed_password="x",
            role=UserRole.admin,
        )
        session.add(user)
        await session.flush()

        document = Document(
            filename="file.pdf",
            storage_key="k/file.pdf",
            file_hash=uuid.uuid4().hex,
            size_bytes=1,
            mime_type="application/pdf",
            status=DocumentStatus.ready,
            uploaded_by=user.id,
        )
        session.add(document)
        await session.flush()

        chunk_id = uuid.uuid4()
        chunk = DocumentChunk(
            id=chunk_id,
            document_id=document.id,
            chunk_index=0,
            content="chunk text",
            content_hash=uuid.uuid4().hex,
            # I5: the Qdrant point id is the chunk row id itself.
            qdrant_point_id=chunk_id,
            embedding_model="test",
        )
        session.add(chunk)
        await session.flush()
        # Re-read in a fresh identity state: the in-memory assert alone is a
        # tautology (same variable assigned to both fields).
        session.expunge(chunk)
        reloaded = await session.get(DocumentChunk, chunk_id)
        assert reloaded is not None and reloaded.qdrant_point_id == reloaded.id == chunk_id

        chat = Chat(user_id=user.id, title="chat")
        session.add(chat)
        await session.flush()

        message = Message(chat_id=chat.id, role=MessageRole.user, content="hi")
        session.add(message)
        await session.flush()

        citation = Citation(
            message_id=message.id,
            chunk_id=chunk.id,
            document_id=document.id,
            source_text="cited text",
            position=0,
        )
        session.add(citation)
        await session.commit()

        document_id = document.id
        citation_id = citation.id

    async with session_factory() as session:
        await documents.delete_document(document_id, db=session, _=None)

    async with session_factory() as session:
        assert (
            await session.execute(select(Document).where(Document.id == document_id))
        ).scalar_one_or_none() is None

        stored = (
            await session.execute(select(Citation).where(Citation.id == citation_id))
        ).scalar_one()
        assert stored.chunk_id is None
        assert stored.document_id is None
        assert stored.source_text == "cited text"

        payload = CitationRead.model_validate(stored)
        assert payload.chunk_id is None and payload.document_id is None

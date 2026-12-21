import os
import uuid

import pytest
import pytest_asyncio
from app.core.config import settings
from app.models import Document, User
from app.models.document_index_status import DocumentIndexStatus
from app.models.enums import DocumentStatus, UserRole
from app.services.indexing import _mark_index_current
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tests.conftest import truncate_tables

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL is not set")


@pytest_asyncio.fixture
async def session_factory():
    """Real Postgres: the partial unique index uq_doc_index_current only exists there."""
    engine = create_async_engine(TEST_DATABASE_URL)
    await truncate_tables(engine)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await truncate_tables(engine)
        await engine.dispose()


@pytest.mark.asyncio
async def test_mark_index_current_switches_collection_under_unique_index(
    session_factory,
) -> None:
    async with session_factory() as db:
        user = User(
            id=uuid.uuid4(),
            email="idx@example.com",
            first_name="Idx",
            last_name="Test",
            hashed_password="x",
            role=UserRole.admin,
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
        db.add_all([user, document])
        await db.flush()
        db.add(
            DocumentIndexStatus(
                document_id=document.id,
                qdrant_collection="document_chunks_old",
                embedding_model="old-model",
                sparse_model=None,
                chunk_count=9,
                is_current=True,
            )
        )
        await db.commit()

        await _mark_index_current(db, document, chunk_count=3)
        await db.commit()

        rows = (
            (
                await db.execute(
                    select(DocumentIndexStatus).where(
                        DocumentIndexStatus.document_id == document.id
                    )
                )
            )
            .scalars()
            .all()
        )
        current_rows = [row for row in rows if row.is_current]
        assert len(current_rows) == 1
        assert current_rows[0].qdrant_collection == settings.qdrant_collection
        assert current_rows[0].embedding_model == settings.embedding_model
        assert current_rows[0].sparse_model == settings.sparse_model
        assert current_rows[0].chunk_count == 3
        old_row = next(row for row in rows if row.qdrant_collection == "document_chunks_old")
        assert old_row.is_current is False
        current_count = await db.scalar(
            select(func.count())
            .select_from(DocumentIndexStatus)
            .where(
                DocumentIndexStatus.document_id == document.id,
                DocumentIndexStatus.is_current.is_(True),
            )
        )
        assert current_count == 1

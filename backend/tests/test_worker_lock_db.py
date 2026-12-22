import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from app.api.v1 import documents
from app.models import Document, User
from app.models.enums import DocumentStatus, UserRole
from app.workers import indexer
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tests.conftest import truncate_tables

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL is not set")


@pytest_asyncio.fixture
async def test_engine():
    """Real Postgres: the advisory lock only exists in the database."""
    engine = create_async_engine(TEST_DATABASE_URL)
    await truncate_tables(engine)
    try:
        yield engine
    finally:
        await truncate_tables(engine)
        await engine.dispose()


@pytest.mark.asyncio
async def test_parallel_indexing_of_one_document_runs_once(test_engine, monkeypatch) -> None:
    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as db:
        user = User(
            id=uuid.uuid4(),
            email="lock@example.com",
            first_name="Lock",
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
            status=DocumentStatus.pending,
            uploaded_by=user.id,
        )
        db.add_all([user, document])
        await db.commit()

    runs: list[uuid.UUID] = []
    active = 0
    overlapped = False

    async def slow_index(_db, doc):
        nonlocal active, overlapped
        active += 1
        overlapped = overlapped or active > 1
        runs.append(doc.id)
        await asyncio.sleep(0.3)
        active -= 1
        return 1

    monkeypatch.setattr(indexer, "AsyncSessionLocal", session_factory)
    monkeypatch.setattr(indexer, "engine", test_engine)
    monkeypatch.setattr(indexer, "index_document", slow_index)

    await asyncio.gather(
        indexer.process_document_async(str(document.id)),
        indexer.process_document_async(str(document.id)),
    )

    assert runs == [document.id]  # the second worker exited without indexing
    assert not overlapped

    await indexer.process_document_async(str(document.id), force=True)
    assert runs == [document.id, document.id]  # lock released, next run proceeds
    async with session_factory() as db:
        refreshed = await db.get(Document, document.id)
        assert refreshed.status == DocumentStatus.ready


@pytest.mark.asyncio
async def test_delete_waits_for_running_indexer_lock(test_engine, monkeypatch) -> None:
    doc_id = uuid.uuid4()
    monkeypatch.setattr(indexer, "engine", test_engine)
    held = await indexer._try_advisory_lock(doc_id)
    assert held is not None
    try:
        delete_lock = asyncio.create_task(indexer.lock_document_for_delete(doc_id))
        await asyncio.sleep(0.1)
        assert not delete_lock.done()  # waits while the indexer owns the document
        await indexer._release_advisory_lock(held, doc_id)
        held = None
        acquired = await asyncio.wait_for(delete_lock, timeout=5)
        await indexer.release_document_lock(acquired, doc_id)
    finally:
        if held is not None:
            await indexer._release_advisory_lock(held, doc_id)


@pytest.mark.asyncio
async def test_delete_document_waits_for_indexer_lock_then_cleans_up(
    test_engine, monkeypatch
) -> None:
    session_factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        admin_user = User(
            id=uuid.uuid4(),
            email="admin-delete@example.com",
            first_name="Admin",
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
            uploaded_by=admin_user.id,
        )
        session.add_all([admin_user, document])
        await session.commit()
        document_id = document.id

    monkeypatch.setattr(indexer, "engine", test_engine)
    held = await indexer._try_advisory_lock(document_id)
    assert held is not None

    events: list[str] = []

    async def fake_qdrant_delete(_document_id):
        events.append("qdrant")

    def fake_minio_delete(_storage_key):
        events.append("minio")

    monkeypatch.setattr(documents.qdrant_store, "delete_by_document_id", fake_qdrant_delete)
    monkeypatch.setattr(documents.minio_storage, "delete_file", fake_minio_delete)

    try:
        async with session_factory() as session:
            task = asyncio.create_task(
                documents.delete_document(document_id, db=session, _=admin_user)
            )
            await asyncio.sleep(0.1)
            assert not task.done()  # waits while the indexer owns the document

            await indexer._release_advisory_lock(held, document_id)
            held = None
            await asyncio.wait_for(task, timeout=5)
    finally:
        if held is not None:
            await indexer._release_advisory_lock(held, document_id)

    async with session_factory() as session:
        assert await session.get(Document, document_id) is None
    assert events == ["qdrant", "minio"]

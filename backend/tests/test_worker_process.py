import uuid
from unittest.mock import AsyncMock

import pytest
from app.models.document import Document
from app.models.document_index_status import DocumentIndexStatus
from app.models.enums import DocumentStatus
from app.workers import indexer

from tests.conftest import StatementSession


def _document(**overrides) -> Document:
    base = dict(
        filename="doc.pdf",
        storage_key="k/doc.pdf",
        file_hash=uuid.uuid4().hex,
        size_bytes=10,
        mime_type="application/pdf",
        status=DocumentStatus.pending,
        uploaded_by=uuid.uuid4(),
    )
    base.update(overrides)
    return Document(id=uuid.uuid4(), **base)


@pytest.fixture
def session(monkeypatch):
    db = StatementSession()
    monkeypatch.setattr(indexer, "AsyncSessionLocal", lambda: db)
    monkeypatch.setattr(indexer, "_try_advisory_lock", AsyncMock(return_value=object()))
    monkeypatch.setattr(indexer, "_release_advisory_lock", AsyncMock())
    return db


@pytest.mark.asyncio
async def test_process_document_bad_uuid_is_skipped(session) -> None:
    await indexer.process_document_async("not-a-uuid")
    assert session.commits == 0


@pytest.mark.asyncio
async def test_process_document_missing_document_is_skipped(session) -> None:
    await indexer.process_document_async(str(uuid.uuid4()))
    assert session.commits == 0


@pytest.mark.asyncio
async def test_process_document_success_marks_ready(session, monkeypatch) -> None:
    doc = _document(status=DocumentStatus.failed, error_message="old error")
    session.rows[Document] = [doc]
    mock_index = AsyncMock(return_value=3)
    monkeypatch.setattr(indexer, "index_document", mock_index)

    await indexer.process_document_async(str(doc.id))

    mock_index.assert_awaited_once_with(session, doc)
    assert doc.status == DocumentStatus.ready
    assert doc.error_message is None  # previous error cleared on retry
    assert session.commits == 2  # processing + ready
    assert session.rollbacks == 0


@pytest.mark.asyncio
async def test_process_document_failure_marks_failed_with_message(session, monkeypatch) -> None:
    doc = _document()
    session.rows[Document] = [doc]
    monkeypatch.setattr(
        indexer, "index_document", AsyncMock(side_effect=ValueError("boom details"))
    )

    with pytest.raises(ValueError, match="boom details"):
        await indexer.process_document_async(str(doc.id))

    assert doc.status == DocumentStatus.failed
    assert doc.error_message == "boom details"
    assert session.rollbacks == 1
    assert session.commits == 2  # processing + failed-mark


@pytest.mark.asyncio
async def test_reindex_failure_keeps_ready_document_with_live_index(session, monkeypatch) -> None:
    doc = _document(status=DocumentStatus.ready)
    session.rows[Document] = [doc]
    session.rows[DocumentIndexStatus] = [
        DocumentIndexStatus(
            id=uuid.uuid4(),
            document_id=doc.id,
            embedding_model="text-embedding-3-small",
            qdrant_collection="document_chunks",
            chunk_count=2,
            is_current=True,
        )
    ]
    monkeypatch.setattr(
        indexer, "index_document", AsyncMock(side_effect=ValueError("reindex boom"))
    )

    with pytest.raises(ValueError, match="reindex boom"):
        await indexer.process_document_async(str(doc.id), force=True)

    assert doc.status == DocumentStatus.ready  # old index is still live
    assert doc.error_message == "reindex boom"
    assert session.rollbacks == 1


@pytest.mark.asyncio
async def test_duplicate_task_on_ready_document_is_skipped(session, monkeypatch) -> None:
    doc = _document(status=DocumentStatus.ready)
    session.rows[Document] = [doc]
    mock_index = AsyncMock(return_value=1)
    monkeypatch.setattr(indexer, "index_document", mock_index)

    await indexer.process_document_async(str(doc.id))

    mock_index.assert_not_awaited()
    assert session.commits == 0


@pytest.mark.asyncio
async def test_process_document_releases_lock_even_on_failure(session, monkeypatch) -> None:
    doc = _document()
    session.rows[Document] = [doc]
    monkeypatch.setattr(indexer, "index_document", AsyncMock(side_effect=ValueError("boom")))

    with pytest.raises(ValueError, match="boom"):
        await indexer.process_document_async(str(doc.id))

    indexer._release_advisory_lock.assert_awaited_once_with(
        indexer._try_advisory_lock.return_value, doc.id
    )

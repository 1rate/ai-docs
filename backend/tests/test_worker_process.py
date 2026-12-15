import asyncio
import uuid
from unittest.mock import AsyncMock

import pytest
from app.models.document import Document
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
    return db


@pytest.mark.asyncio
async def test_process_document_bad_uuid_is_skipped(session) -> None:
    await indexer.process_document("not-a-uuid")
    assert session.commits == 0


@pytest.mark.asyncio
async def test_process_document_missing_document_is_skipped(session) -> None:
    await indexer.process_document(str(uuid.uuid4()))
    assert session.commits == 0


@pytest.mark.asyncio
async def test_process_document_success_marks_ready(session, monkeypatch) -> None:
    doc = _document()
    session.rows[Document] = [doc]
    monkeypatch.setattr(indexer, "index_document", AsyncMock(return_value=3))

    await indexer.process_document(str(doc.id))

    assert doc.status == DocumentStatus.ready
    assert doc.error_message is None


@pytest.mark.asyncio
async def test_process_document_failure_marks_failed_with_message(session, monkeypatch) -> None:
    doc = _document()
    session.rows[Document] = [doc]
    monkeypatch.setattr(
        indexer, "index_document", AsyncMock(side_effect=ValueError("boom details"))
    )

    await indexer.process_document(str(doc.id))

    assert doc.status == DocumentStatus.failed
    assert doc.error_message == "boom details"


@pytest.mark.asyncio
async def test_run_worker_continues_after_bad_queue_entries(session, monkeypatch) -> None:
    # I12: a bad id (and a failing document) must not stop the loop.
    good = _document()
    failing = _document(filename="bad.pdf")
    session.rows[Document] = [good, failing]

    async def fake_index(db, document):
        if document.id == failing.id:
            raise RuntimeError("index boom")
        return 1

    queue = iter(["not-a-uuid", str(failing.id), str(good.id)])

    async def fake_dequeue(timeout_seconds=5):
        try:
            return next(queue)
        except StopIteration:
            raise asyncio.CancelledError from None

    monkeypatch.setattr(indexer, "index_document", fake_index)
    monkeypatch.setattr(indexer, "dequeue_document_indexing", fake_dequeue)
    monkeypatch.setattr(indexer, "requeue_stale_documents", AsyncMock(return_value=0))

    with pytest.raises(asyncio.CancelledError):
        await indexer.run_worker()

    assert failing.status == DocumentStatus.failed
    assert failing.error_message == "index boom"
    assert good.status == DocumentStatus.ready

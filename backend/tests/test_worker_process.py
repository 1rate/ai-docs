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
    doc = _document(status=DocumentStatus.failed, error_message="old error")
    session.rows[Document] = [doc]
    mock_index = AsyncMock(return_value=3)
    monkeypatch.setattr(indexer, "index_document", mock_index)

    await indexer.process_document(str(doc.id))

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

    await indexer.process_document(str(doc.id))

    assert doc.status == DocumentStatus.failed
    assert doc.error_message == "boom details"
    assert session.rollbacks == 1
    assert session.commits == 2  # processing + failed-mark


@pytest.mark.asyncio
async def test_run_worker_continues_after_bad_queue_entries(session, monkeypatch) -> None:
    # I12: an exception escaping process_document and None polls (periodic
    # requeue) must not stop the loop (review finding).
    good = _document()
    session.rows[Document] = [good]
    real_process = indexer.process_document
    calls: list[str] = []

    async def flaky_process(document_id: str) -> None:
        calls.append(document_id)
        if document_id == "explode":
            raise RuntimeError("process exploded")
        await real_process(document_id)

    queue = iter(
        ["not-a-uuid", "explode", *([None] * indexer.REQUEUE_EVERY_EMPTY_POLLS), str(good.id)]
    )

    async def fake_dequeue(timeout_seconds=5):
        try:
            return next(queue)
        except StopIteration:
            raise asyncio.CancelledError from None

    monkeypatch.setattr(indexer, "index_document", AsyncMock(return_value=1))
    monkeypatch.setattr(indexer, "dequeue_document_indexing", fake_dequeue)
    monkeypatch.setattr(indexer, "process_document", flaky_process)
    requeue = AsyncMock(return_value=0)
    monkeypatch.setattr(indexer, "requeue_stale_documents", requeue)

    task = asyncio.create_task(indexer.run_worker())
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(asyncio.shield(task), timeout=5)

    assert good.status == DocumentStatus.ready
    assert calls[0] == "not-a-uuid" and "explode" in calls and str(good.id) in calls
    # startup sweep + one periodic requeue after REQUEUE_EVERY_EMPTY_POLLS Nones
    assert requeue.await_count == 2

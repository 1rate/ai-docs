import asyncio
import uuid

import pytest
from app.models.document import Document
from app.models.enums import DocumentStatus
from app.workers import indexer

from tests.conftest import StatementSession


def _document(status: DocumentStatus) -> Document:
    return Document(
        id=uuid.uuid4(),
        filename="doc.pdf",
        storage_key="k/doc.pdf",
        file_hash=uuid.uuid4().hex,
        size_bytes=1,
        mime_type="application/pdf",
        status=status,
        uploaded_by=uuid.uuid4(),
    )


@pytest.mark.asyncio
async def test_requeue_stale_documents_resets_only_stale_and_enqueues(monkeypatch) -> None:
    # I11 on a statement-executing fake: the status filter in the SELECT is
    # actually run, so ready/failed documents must not be requeued.
    pending = _document(DocumentStatus.pending)
    processing = _document(DocumentStatus.processing)
    ready = _document(DocumentStatus.ready)
    failed = _document(DocumentStatus.failed)
    db = StatementSession({Document: [pending, processing, ready, failed]})
    enqueued: list[str] = []

    async def flaky_enqueue(document_id):
        enqueued.append(document_id)
        if len(enqueued) == 1:
            raise ConnectionError("redis down")

    monkeypatch.setattr(indexer, "AsyncSessionLocal", lambda: db)
    monkeypatch.setattr(indexer, "enqueue_document_indexing", flaky_enqueue)

    count = await indexer.requeue_stale_documents()

    assert count == 2
    assert pending.status == DocumentStatus.pending
    assert processing.status == DocumentStatus.pending
    assert ready.status == DocumentStatus.ready
    assert failed.status == DocumentStatus.failed
    # one failed enqueue must not stop the remaining documents (I12)
    assert enqueued == [str(pending.id), str(processing.id)]
    assert db.commits == 1


@pytest.mark.asyncio
async def test_run_worker_requeues_after_periodic_empty_polls(monkeypatch) -> None:
    calls = {"dequeue": 0, "requeue": 0}

    async def always_empty_dequeue(timeout_seconds=5):
        calls["dequeue"] += 1
        if calls["dequeue"] > indexer.REQUEUE_EVERY_EMPTY_POLLS:
            raise asyncio.CancelledError
        return None

    async def fake_requeue():
        calls["requeue"] += 1
        return 0

    monkeypatch.setattr(indexer, "dequeue_document_indexing", always_empty_dequeue)
    monkeypatch.setattr(indexer, "requeue_stale_documents", fake_requeue)

    with pytest.raises(asyncio.CancelledError):
        await indexer.run_worker()

    # startup sweep + exactly one periodic sweep, not one per empty poll
    assert calls["requeue"] == 2

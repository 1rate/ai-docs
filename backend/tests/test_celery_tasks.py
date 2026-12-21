import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.models.document import Document
from app.models.enums import DocumentStatus
from app.workers import celery_app as celery_app_module
from app.workers import indexer
from app.workers.celery_app import celery_app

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
        updated_at=datetime.now(timezone.utc),
    )
    base.update(overrides)
    return Document(id=uuid.uuid4(), **base)


def test_celery_redelivers_lost_tasks_one_at_a_time() -> None:
    assert celery_app.conf.task_acks_late is True
    assert celery_app.conf.worker_prefetch_multiplier == 1
    assert celery_app.conf.task_reject_on_worker_lost is True


def test_run_async_reuses_one_event_loop() -> None:
    async def current_loop():
        return asyncio.get_running_loop()

    first = celery_app_module.run_async(current_loop())
    second = celery_app_module.run_async(current_loop())
    assert first is second


@pytest.mark.asyncio
async def test_requeue_stale_enqueues_only_documents_past_their_cutoff(monkeypatch) -> None:
    now = datetime.now(timezone.utc)
    stale_pending = _document(
        status=DocumentStatus.pending, updated_at=now - timedelta(seconds=180)
    )
    fresh_pending = _document(status=DocumentStatus.pending, updated_at=now)
    stale_processing = _document(
        status=DocumentStatus.processing, updated_at=now - timedelta(hours=2)
    )
    fresh_processing = _document(
        status=DocumentStatus.processing, updated_at=now - timedelta(seconds=120)
    )
    stale_ready = _document(status=DocumentStatus.ready, updated_at=now - timedelta(days=1))

    db = StatementSession()
    db.rows[Document] = [
        stale_pending,
        fresh_pending,
        stale_processing,
        fresh_processing,
        stale_ready,
    ]
    monkeypatch.setattr(indexer, "AsyncSessionLocal", lambda: db)
    scheduled: list[str] = []
    monkeypatch.setattr(
        celery_app_module,
        "process_document_task",
        SimpleNamespace(delay=lambda document_id: scheduled.append(document_id)),
    )

    count = await indexer.requeue_stale_async()

    assert count == 2
    assert sorted(scheduled) == sorted([str(stale_pending.id), str(stale_processing.id)])


@pytest.mark.asyncio
async def test_requeue_stale_keeps_going_when_broker_rejects_one(monkeypatch) -> None:
    now = datetime.now(timezone.utc)
    first = _document(status=DocumentStatus.pending, updated_at=now - timedelta(hours=1))
    second = _document(status=DocumentStatus.pending, updated_at=now - timedelta(hours=1))
    db = StatementSession()
    db.rows[Document] = [first, second]
    monkeypatch.setattr(indexer, "AsyncSessionLocal", lambda: db)
    scheduled: list[str] = []

    def delay(document_id: str) -> None:
        if document_id == str(first.id):
            raise ConnectionError("broker down")
        scheduled.append(document_id)

    monkeypatch.setattr(celery_app_module, "process_document_task", SimpleNamespace(delay=delay))

    # Only successfully enqueued documents count as requeued.
    assert await indexer.requeue_stale_async() == 1
    assert scheduled == [str(second.id)]


@pytest.mark.asyncio
async def test_process_document_skips_while_another_worker_holds_the_lock(monkeypatch) -> None:
    doc = _document()
    db = StatementSession()
    db.rows[Document] = [doc]
    monkeypatch.setattr(indexer, "AsyncSessionLocal", lambda: db)
    monkeypatch.setattr(indexer, "_try_advisory_lock", AsyncMock(return_value=None))
    release = AsyncMock()
    monkeypatch.setattr(indexer, "_release_advisory_lock", release)
    mock_index = AsyncMock(return_value=1)
    monkeypatch.setattr(indexer, "index_document", mock_index)

    await indexer.process_document_async(str(doc.id))

    mock_index.assert_not_awaited()
    release.assert_not_awaited()
    assert doc.status == DocumentStatus.pending
    assert db.commits == 0

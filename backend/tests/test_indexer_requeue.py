import asyncio
import uuid

import pytest
from app.workers import indexer


class FakeScalars:
    def __init__(self, items) -> None:
        self._items = items

    def all(self):
        return list(self._items)


class FakeResult:
    def __init__(self, items) -> None:
        self._items = items

    def scalars(self):
        return FakeScalars(self._items)


class FakeSession:
    def __init__(self, document_ids) -> None:
        self.document_ids = document_ids
        self.statements = []
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def execute(self, statement):
        self.statements.append(statement)
        return FakeResult(self.document_ids)

    async def commit(self):
        self.commits += 1


@pytest.mark.asyncio
async def test_requeue_stale_documents_resets_status_and_enqueues(monkeypatch) -> None:
    document_ids = [uuid.uuid4(), uuid.uuid4()]
    session = FakeSession(document_ids)
    enqueued: list[str] = []

    async def flaky_enqueue(document_id):
        enqueued.append(document_id)
        if len(enqueued) == 1:
            raise ConnectionError("redis down")

    monkeypatch.setattr(indexer, "AsyncSessionLocal", lambda: session)
    monkeypatch.setattr(indexer, "enqueue_document_indexing", flaky_enqueue)

    count = await indexer.requeue_stale_documents()

    assert count == 2
    assert session.commits == 1
    assert len(session.statements) == 2
    assert "status=" in str(session.statements[1])
    # one failed enqueue must not stop the remaining documents
    assert enqueued == [str(document_ids[0]), str(document_ids[1])]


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

import uuid
from types import SimpleNamespace

import pytest
from app.api.v1 import documents
from fastapi import HTTPException


class _FakeDb:
    def __init__(self, calls: list[str], documents: list) -> None:
        self.calls = calls
        self.documents = list(documents)
        self.fail_commit = False

    async def execute(self, _statement):
        self.calls.append("select")
        document = self.documents.pop(0) if self.documents else None

        class FakeResult:
            def scalar_one_or_none(self):
                return document

        return FakeResult()

    async def delete(self, _document):
        self.calls.append("delete")

    async def commit(self):
        self.calls.append("commit")
        if self.fail_commit:
            raise RuntimeError("commit failed")


def _patch_side_effects(
    monkeypatch,
    calls: list[str],
    *,
    qdrant_failures: int = 0,
    minio_fail: bool = False,
    minio_failures: int = 0,
) -> None:
    async def fake_lock(_document_id):
        calls.append("lock")
        return object()

    async def fake_release(_lock, _document_id):
        calls.append("release")

    async def fake_bump():
        calls.append("bump")

    qdrant_calls = 0

    async def fake_qdrant(_document_id):
        nonlocal qdrant_calls
        qdrant_calls += 1
        calls.append("qdrant")
        if qdrant_calls <= qdrant_failures:
            raise ConnectionError("qdrant down")

    minio_calls = 0

    def fake_minio(_storage_key):
        nonlocal minio_calls
        minio_calls += 1
        calls.append("minio")
        if minio_fail or minio_calls <= minio_failures:
            raise ConnectionError("minio down")

    monkeypatch.setattr(documents, "lock_document_for_delete", fake_lock)
    monkeypatch.setattr(documents, "release_document_lock", fake_release)
    monkeypatch.setattr(documents, "bump_index_version", fake_bump)
    monkeypatch.setattr(documents.qdrant_store, "delete_by_document_id", fake_qdrant)
    monkeypatch.setattr(documents.minio_storage, "delete_file", fake_minio)
    monkeypatch.setattr(documents, "VECTOR_CLEANUP_RETRY_SECONDS", 0)


@pytest.mark.asyncio
async def test_delete_document_commits_row_then_releases_lock_then_removes_vectors_and_file(
    monkeypatch,
) -> None:
    calls: list[str] = []
    document = SimpleNamespace(id=uuid.uuid4(), storage_key="k/file.pdf")
    db = _FakeDb(calls, [document, document])
    _patch_side_effects(monkeypatch, calls)

    await documents.delete_document(document.id, db=db, _=None)

    assert calls == [
        "select",
        "lock",
        "select",
        "delete",
        "commit",
        "bump",
        "release",
        "qdrant",
        "minio",
    ]


@pytest.mark.asyncio
async def test_delete_document_retries_vector_cleanup_after_commit_and_tolerates_failure(
    monkeypatch,
) -> None:
    calls: list[str] = []
    document = SimpleNamespace(id=uuid.uuid4(), storage_key="k/file.pdf")
    db = _FakeDb(calls, [document, document])
    _patch_side_effects(monkeypatch, calls, qdrant_failures=2, minio_fail=True)

    await documents.delete_document(document.id, db=db, _=None)

    assert calls == [
        "select",
        "lock",
        "select",
        "delete",
        "commit",
        "bump",
        "release",
        "qdrant",
        "qdrant",
        "qdrant",
        "minio",
        "minio",
        "minio",
    ]


@pytest.mark.asyncio
async def test_delete_document_retries_file_cleanup_when_minio_recovers(monkeypatch) -> None:
    calls: list[str] = []
    document = SimpleNamespace(id=uuid.uuid4(), storage_key="k/file.pdf")
    db = _FakeDb(calls, [document, document])
    _patch_side_effects(monkeypatch, calls, minio_failures=2)

    await documents.delete_document(document.id, db=db, _=None)

    assert calls == [
        "select",
        "lock",
        "select",
        "delete",
        "commit",
        "bump",
        "release",
        "qdrant",
        "minio",
        "minio",
        "minio",
    ]


@pytest.mark.asyncio
async def test_delete_document_releases_lock_when_commit_fails(monkeypatch) -> None:
    calls: list[str] = []
    document = SimpleNamespace(id=uuid.uuid4(), storage_key="k/file.pdf")
    db = _FakeDb(calls, [document, document])
    db.fail_commit = True
    _patch_side_effects(monkeypatch, calls)

    with pytest.raises(RuntimeError, match="commit failed"):
        await documents.delete_document(document.id, db=db, _=None)

    assert calls == ["select", "lock", "select", "delete", "commit", "release"]


@pytest.mark.asyncio
async def test_delete_document_returns_404_if_row_disappears_before_lock(monkeypatch) -> None:
    calls: list[str] = []
    document = SimpleNamespace(id=uuid.uuid4(), storage_key="k/file.pdf")
    db = _FakeDb(calls, [document])
    _patch_side_effects(monkeypatch, calls)

    with pytest.raises(HTTPException) as exc_info:
        await documents.delete_document(document.id, db=db, _=None)

    assert exc_info.value.status_code == 404
    assert calls == ["select", "lock", "select", "release"]

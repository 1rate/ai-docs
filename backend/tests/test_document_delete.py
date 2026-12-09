import uuid
from types import SimpleNamespace

import pytest
from app.api.v1 import documents
from fastapi import HTTPException


def _fake_db(calls: list[str], document=None) -> SimpleNamespace:
    class FakeResult:
        def scalar_one_or_none(self):
            return document

    class FakeDb:
        async def execute(self, _statement):
            calls.append("select")
            return FakeResult()

        async def delete(self, _document):
            calls.append("delete")

        async def commit(self):
            calls.append("commit")

    return FakeDb()


@pytest.mark.asyncio
async def test_delete_document_removes_vectors_before_row_and_tolerates_minio_failure(
    monkeypatch,
) -> None:
    calls: list[str] = []
    document = SimpleNamespace(id=uuid.uuid4(), storage_key="k/file.pdf")

    async def fake_qdrant(_document_id):
        calls.append("qdrant")

    def broken_minio(_storage_key):
        calls.append("minio")
        raise ConnectionError("minio down")

    monkeypatch.setattr(documents.qdrant_store, "delete_by_document_id", fake_qdrant)
    monkeypatch.setattr(documents.minio_storage, "delete_file", broken_minio)

    await documents.delete_document(document.id, db=_fake_db(calls, document), _=None)

    assert calls == ["select", "qdrant", "delete", "commit", "minio"]


@pytest.mark.asyncio
async def test_delete_document_returns_503_and_keeps_row_when_vectors_fail(monkeypatch) -> None:
    calls: list[str] = []
    document = SimpleNamespace(id=uuid.uuid4(), storage_key="k/file.pdf")

    async def broken_qdrant(_document_id):
        calls.append("qdrant")
        raise ConnectionError("qdrant down")

    monkeypatch.setattr(documents.qdrant_store, "delete_by_document_id", broken_qdrant)

    with pytest.raises(HTTPException) as exc_info:
        await documents.delete_document(document.id, db=_fake_db(calls, document), _=None)

    assert exc_info.value.status_code == 503
    assert calls == ["select", "qdrant"]

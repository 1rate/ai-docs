import uuid
from types import SimpleNamespace

import pytest
from app.api.v1 import documents


@pytest.mark.asyncio
async def test_delete_document_commits_before_cleanup_and_tolerates_failures(monkeypatch) -> None:
    calls: list[str] = []
    document = SimpleNamespace(id=uuid.uuid4(), storage_key="k/file.pdf")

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

    async def broken_qdrant(_document_id):
        calls.append("qdrant")
        raise ConnectionError("qdrant down")

    def broken_minio(_storage_key):
        calls.append("minio")
        raise ConnectionError("minio down")

    monkeypatch.setattr(documents.qdrant_store, "delete_by_document_id", broken_qdrant)
    monkeypatch.setattr(documents.minio_storage, "delete_file", broken_minio)

    await documents.delete_document(document.id, db=FakeDb(), _=None)

    assert calls == ["select", "delete", "commit", "qdrant", "minio"]

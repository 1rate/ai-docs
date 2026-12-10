import uuid
from io import BytesIO
from types import SimpleNamespace

import pytest
from app.api.v1 import documents
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from starlette.datastructures import Headers, UploadFile


def _upload(
    content: bytes,
    content_type: str = "application/pdf",
    filename: str = "doc.pdf",
) -> UploadFile:
    return UploadFile(
        file=BytesIO(content),
        filename=filename,
        headers=Headers({"content-type": content_type}),
    )


@pytest.mark.asyncio
async def test_upload_rejects_oversized_file_without_reading_it_all() -> None:
    file = _upload(b"x" * (documents.MAX_UPLOAD_BYTES + 2))

    with pytest.raises(HTTPException) as error:
        await documents.upload_document(file=file, db=None, admin=None)

    assert error.value.status_code == 400
    assert error.value.detail == "File too large (max 20MB)"
    assert file.file.tell() == documents.MAX_UPLOAD_BYTES + 1


@pytest.mark.asyncio
async def test_upload_rejects_unsupported_content_type() -> None:
    file = _upload(b"hello", content_type="image/png", filename="doc.png")

    with pytest.raises(HTTPException) as error:
        await documents.upload_document(file=file, db=None, admin=None)

    assert error.value.status_code == 400
    assert error.value.detail == "Unsupported content type: image/png"


@pytest.mark.asyncio
async def test_upload_duplicate_race_returns_409_and_deletes_orphan(monkeypatch) -> None:
    uploaded: list[str] = []
    deleted: list[str] = []

    def fake_upload(*, storage_key, data, length, content_type):
        uploaded.append(storage_key)

    def fake_delete(storage_key):
        deleted.append(storage_key)

    async def unexpected_enqueue(_document_id):
        raise AssertionError("a rejected duplicate must not be enqueued")

    class FakeResult:
        def scalar_one_or_none(self):
            return None

    class FakeDb:
        def __init__(self) -> None:
            self.rolled_back = False

        def add(self, _document) -> None:
            pass

        async def execute(self, _statement):
            return FakeResult()

        async def commit(self):
            raise IntegrityError("INSERT INTO documents", {}, Exception("duplicate key"))

        async def rollback(self):
            self.rolled_back = True

    db = FakeDb()
    monkeypatch.setattr(documents.minio_storage, "upload_file", fake_upload)
    monkeypatch.setattr(documents.minio_storage, "delete_file", fake_delete)
    monkeypatch.setattr(documents, "enqueue_document_indexing", unexpected_enqueue)

    with pytest.raises(HTTPException) as error:
        await documents.upload_document(
            file=_upload(b"concurrent duplicate"),
            db=db,
            admin=SimpleNamespace(id=uuid.uuid4()),
        )

    assert error.value.status_code == 409
    assert error.value.detail == "Document with the same content already exists"
    assert db.rolled_back
    assert uploaded
    assert deleted == uploaded

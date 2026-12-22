import hashlib
import uuid
from io import BytesIO
from types import SimpleNamespace

import pytest
from app.api.v1 import documents
from app.models.document import Document
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from starlette.datastructures import Headers, UploadFile

from tests.conftest import StatementSession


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
async def test_upload_accepts_content_type_with_charset(monkeypatch) -> None:
    _patch_storage(monkeypatch)
    monkeypatch.setattr(documents, "process_document_task", SimpleNamespace(delay=lambda _id: None))
    db = _HappyDb()

    result = await documents.upload_document(
        file=_upload(b"hello", content_type="text/plain; charset=utf-8", filename="doc.txt"),
        db=db,
        admin=SimpleNamespace(id=uuid.uuid4()),
    )

    (document,) = db.added
    assert document.mime_type == "text/plain"
    assert document.status.value == "pending"
    assert result.status.value == "pending"


@pytest.mark.asyncio
async def test_upload_normalizes_content_type_case_and_spaces(monkeypatch) -> None:
    _patch_storage(monkeypatch)
    monkeypatch.setattr(documents, "process_document_task", SimpleNamespace(delay=lambda _id: None))
    db = _HappyDb()

    await documents.upload_document(
        file=_upload(b"hello", content_type="TEXT/PLAIN ; charset=utf-8", filename="doc.txt"),
        db=db,
        admin=SimpleNamespace(id=uuid.uuid4()),
    )

    (document,) = db.added
    assert document.mime_type == "text/plain"


@pytest.mark.asyncio
async def test_upload_duplicate_race_returns_409_and_deletes_orphan(monkeypatch) -> None:
    uploaded: list[str] = []
    deleted: list[str] = []

    def fake_upload(*, storage_key, data, length, content_type):
        uploaded.append(storage_key)

    def fake_delete(storage_key):
        deleted.append(storage_key)

    def unexpected_delay(_document_id):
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
    monkeypatch.setattr(documents, "process_document_task", SimpleNamespace(delay=unexpected_delay))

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


class _HappyDb:
    """Records the added document; execute() returns a preset pre-check row."""

    def __init__(self, existing=None):
        self.existing = existing
        self.added = []
        self.committed = False
        self.rolled_back = False

    async def execute(self, _statement):
        existing = self.existing

        class Result:
            def scalar_one_or_none(self):
                return existing

        return Result()

    def add(self, document) -> None:
        self.added.append(document)

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True

    async def refresh(self, _document) -> None:
        return None


def _patch_storage(monkeypatch, *, uploaded=None, deleted=None, fail_upload=False):
    def fake_upload(*, storage_key, data, length, content_type):
        if fail_upload:
            raise ConnectionError("minio down")
        (uploaded if uploaded is not None else []).append(storage_key)

    def fake_delete(storage_key):
        (deleted if deleted is not None else []).append(storage_key)

    monkeypatch.setattr(documents.minio_storage, "upload_file", fake_upload)
    monkeypatch.setattr(documents.minio_storage, "delete_file", fake_delete)


@pytest.mark.asyncio
async def test_upload_rejects_empty_file(monkeypatch) -> None:
    uploaded: list[str] = []
    _patch_storage(monkeypatch, uploaded=uploaded)

    with pytest.raises(HTTPException) as error:
        await documents.upload_document(
            file=_upload(b""), db=_HappyDb(), admin=SimpleNamespace(id=uuid.uuid4())
        )

    assert error.value.status_code == 400
    assert error.value.detail == "Empty file"
    assert uploaded == []


@pytest.mark.asyncio
async def test_upload_precheck_duplicate_is_409_before_storage(monkeypatch) -> None:
    uploaded: list[str] = []
    _patch_storage(monkeypatch, uploaded=uploaded)
    content = b"duplicate content"
    existing = Document(
        id=uuid.uuid4(),
        filename="existing.pdf",
        storage_key="k/existing.pdf",
        file_hash=hashlib.sha256(content).hexdigest(),
        size_bytes=len(content),
        mime_type="application/pdf",
        uploaded_by=uuid.uuid4(),
    )
    db = StatementSession({Document: [existing]})

    with pytest.raises(HTTPException) as error:
        await documents.upload_document(
            file=_upload(content),
            db=db,
            admin=SimpleNamespace(id=uuid.uuid4()),
        )

    assert error.value.status_code == 409
    assert uploaded == []  # rejected before any storage write (D4)
    assert db.added == []


@pytest.mark.asyncio
async def test_upload_minio_failure_is_502_and_no_db_row(monkeypatch) -> None:
    _patch_storage(monkeypatch, fail_upload=True)
    db = _HappyDb()

    with pytest.raises(HTTPException) as error:
        await documents.upload_document(
            file=_upload(b"some content"), db=db, admin=SimpleNamespace(id=uuid.uuid4())
        )

    assert error.value.status_code == 502
    assert db.added == []
    assert not db.committed


@pytest.mark.asyncio
async def test_upload_enqueue_failure_leaves_committed_pending_document(monkeypatch) -> None:
    deleted: list[str] = []
    _patch_storage(monkeypatch, uploaded=[], deleted=deleted)

    def broken_delay(_document_id):
        raise ConnectionError("redis down")

    monkeypatch.setattr(documents, "process_document_task", SimpleNamespace(delay=broken_delay))
    db = _HappyDb()
    admin = SimpleNamespace(id=uuid.uuid4())

    result = await documents.upload_document(file=_upload(b"queued later"), db=db, admin=admin)

    # D6: the row is committed as pending; the worker requeue sweep owns recovery.
    assert result.status.value == "pending"
    assert db.committed
    assert db.added[0].status.value == "pending"
    assert deleted == []  # committed row must keep its storage object


@pytest.mark.asyncio
async def test_upload_happy_path_metadata(monkeypatch) -> None:
    uploaded: list[str] = []
    deleted: list[str] = []
    _patch_storage(monkeypatch, uploaded=uploaded, deleted=deleted)
    enqueued: list[str] = []

    def fake_delay(document_id):
        enqueued.append(document_id)

    monkeypatch.setattr(documents, "process_document_task", SimpleNamespace(delay=fake_delay))
    unrelated = Document(
        id=uuid.uuid4(),
        filename="report.pdf",
        storage_key="k/unrelated.pdf",
        file_hash="different-content-hash",
        size_bytes=1,
        mime_type="application/pdf",
        uploaded_by=uuid.uuid4(),
    )
    db = StatementSession({Document: [unrelated]})
    admin = SimpleNamespace(id=uuid.uuid4())
    content = b"%PDF-fake-content"

    result = await documents.upload_document(
        file=_upload(content, filename="report.pdf"), db=db, admin=admin
    )

    (document,) = db.added
    assert result.id == document.id
    assert result.status.value == "pending"
    assert document.status.value == "pending"
    assert document.uploaded_by == admin.id
    assert document.storage_key == f"{document.id}/report.pdf"
    assert document.size_bytes == len(content)
    assert document.file_hash == hashlib.sha256(content).hexdigest()
    assert db.commits == 1
    assert uploaded == [document.storage_key]
    assert enqueued == [str(document.id)]
    assert deleted == []


@pytest.mark.asyncio
async def test_upload_strips_fakepath_from_filename(monkeypatch) -> None:
    _patch_storage(monkeypatch)
    monkeypatch.setattr(documents, "process_document_task", SimpleNamespace(delay=lambda _id: None))
    db = _HappyDb()

    await documents.upload_document(
        file=_upload(b"hello", filename="C:\\fakepath\\doc.pdf"),
        db=db,
        admin=SimpleNamespace(id=uuid.uuid4()),
    )

    (document,) = db.added
    assert document.filename == "doc.pdf"
    assert document.storage_key == f"{document.id}/doc.pdf"


@pytest.mark.asyncio
async def test_upload_strips_relative_path_from_filename(monkeypatch) -> None:
    _patch_storage(monkeypatch)
    monkeypatch.setattr(documents, "process_document_task", SimpleNamespace(delay=lambda _id: None))
    db = _HappyDb()

    await documents.upload_document(
        file=_upload(b"hello", filename="..\\evil.pdf"),
        db=db,
        admin=SimpleNamespace(id=uuid.uuid4()),
    )

    (document,) = db.added
    assert document.filename == "evil.pdf"


@pytest.mark.asyncio
async def test_upload_rejects_filename_longer_than_500(monkeypatch) -> None:
    uploaded: list[str] = []
    _patch_storage(monkeypatch, uploaded=uploaded)

    with pytest.raises(HTTPException) as error:
        await documents.upload_document(
            file=_upload(b"hello", filename="a" * 501),
            db=_HappyDb(),
            admin=SimpleNamespace(id=uuid.uuid4()),
        )

    assert error.value.status_code == 400
    assert error.value.detail == "Filename too long (max 500 characters)"
    assert uploaded == []


@pytest.mark.asyncio
async def test_upload_rejects_filename_with_control_characters(monkeypatch) -> None:
    uploaded: list[str] = []
    _patch_storage(monkeypatch, uploaded=uploaded)

    with pytest.raises(HTTPException) as error:
        await documents.upload_document(
            file=_upload(b"hello", filename="bad\x00name.pdf"),
            db=_HappyDb(),
            admin=SimpleNamespace(id=uuid.uuid4()),
        )

    assert error.value.status_code == 400
    assert error.value.detail == "Invalid filename"
    assert uploaded == []


@pytest.mark.asyncio
async def test_upload_db_error_returns_500_and_deletes_orphan(monkeypatch) -> None:
    uploaded: list[str] = []
    deleted: list[str] = []
    _patch_storage(monkeypatch, uploaded=uploaded, deleted=deleted)

    def unexpected_delay(_document_id):
        raise AssertionError("a failed upload must not be enqueued")

    class FakeDb:
        def __init__(self) -> None:
            self.rolled_back = False

        def add(self, _document) -> None:
            pass

        async def execute(self, _statement):
            class Result:
                def scalar_one_or_none(self):
                    return None

            return Result()

        async def commit(self):
            raise SQLAlchemyError("boom")

        async def rollback(self):
            self.rolled_back = True

    db = FakeDb()
    monkeypatch.setattr(documents, "process_document_task", SimpleNamespace(delay=unexpected_delay))

    with pytest.raises(HTTPException) as error:
        await documents.upload_document(
            file=_upload(b"db error content"),
            db=db,
            admin=SimpleNamespace(id=uuid.uuid4()),
        )

    assert error.value.status_code == 500
    assert error.value.detail == "Failed to store document metadata"
    assert db.rolled_back
    assert uploaded
    assert deleted == uploaded

import uuid
from types import SimpleNamespace

import pytest
from app.api.v1 import documents
from app.core.config import Settings, settings
from app.models.document import Document
from app.models.enums import UserRole
from app.schemas.document import DocumentRead
from app.services import minio_storage
from fastapi import HTTPException, Response
from pydantic import ValidationError


def _response() -> Response:
    return Response()


class _FakeResult:
    def __init__(self, row=None) -> None:
        self._row = row

    def first(self):
        return self._row


class _FakeDb:
    def __init__(self, document, *, can_download: bool = False) -> None:
        self.document = document
        self.can_download = can_download

    async def get(self, _model, _id):
        return self.document

    async def execute(self, _statement):
        return _FakeResult("citation-id" if self.can_download else None)


def _document() -> Document:
    return Document(
        id=uuid.uuid4(),
        filename="doc.pdf",
        storage_key="k/doc.pdf",
        file_hash="h",
        size_bytes=1,
        mime_type="application/pdf",
        uploaded_by=uuid.uuid4(),
    )


@pytest.mark.asyncio
async def test_download_admin_gets_presigned_url(monkeypatch) -> None:
    document = _document()
    sent = []

    def fake_presign(storage_key: str, expires_minutes: int) -> str:
        sent.append((storage_key, expires_minutes))
        return "http://localhost:9000/documents/k/doc.pdf?X-Amz-Signature=x"

    monkeypatch.setattr(minio_storage, "presigned_get_url", fake_presign)
    user = SimpleNamespace(id=uuid.uuid4(), role=UserRole.admin)

    http_response = _response()
    response = await documents.download_document(
        document.id, http_response, db=_FakeDb(document), user=user
    )

    assert http_response.headers["cache-control"] == "private, no-store"
    assert response.url.startswith("http://localhost:9000/")
    assert response.expires_in == 900
    assert sent == [("k/doc.pdf", 15)]


@pytest.mark.asyncio
async def test_download_missing_document_is_404() -> None:
    user = SimpleNamespace(id=uuid.uuid4(), role=UserRole.admin)

    with pytest.raises(HTTPException) as exc:
        await documents.download_document(uuid.uuid4(), _response(), db=_FakeDb(None), user=user)

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_download_user_without_citation_is_403(monkeypatch) -> None:
    document = _document()
    calls: list[tuple[str, int]] = []

    def fake_presign(storage_key: str, expires_minutes: int) -> str:
        calls.append((storage_key, expires_minutes))
        return "http://should-not-be-called"

    monkeypatch.setattr(minio_storage, "presigned_get_url", fake_presign)
    user = SimpleNamespace(id=uuid.uuid4(), role=UserRole.user)

    with pytest.raises(HTTPException) as exc:
        await documents.download_document(
            document.id, _response(), db=_FakeDb(document, can_download=False), user=user
        )

    assert exc.value.status_code == 403
    assert calls == []


def test_download_expire_minutes_rejects_out_of_range_values() -> None:
    with pytest.raises(ValidationError):
        Settings(download_url_expire_minutes=0)
    with pytest.raises(ValidationError):
        Settings(download_url_expire_minutes=10081)


@pytest.mark.asyncio
async def test_download_user_with_citation_is_allowed(monkeypatch) -> None:
    document = _document()
    monkeypatch.setattr(
        minio_storage, "presigned_get_url", lambda *_args: "http://localhost:9000/url"
    )
    user = SimpleNamespace(id=uuid.uuid4(), role=UserRole.user)

    response = await documents.download_document(
        document.id, _response(), db=_FakeDb(document, can_download=True), user=user
    )

    assert response.url == "http://localhost:9000/url"


def test_document_read_hides_storage_key() -> None:
    assert "storage_key" not in DocumentRead.model_fields


def test_presigned_url_uses_public_endpoint(monkeypatch) -> None:
    monkeypatch.setattr(settings, "minio_endpoint", "minio:9000")
    monkeypatch.setattr(settings, "minio_public_endpoint", "localhost:9000")
    monkeypatch.setattr(settings, "minio_public_secure", False)
    real_minio = minio_storage.Minio
    endpoints = []
    regions = []

    def fake_minio(endpoint, **kwargs):
        endpoints.append(endpoint)
        regions.append(kwargs.get("region"))
        return real_minio(endpoint, **kwargs)

    def fail_url_open(*_args, **_kwargs):
        raise AssertionError("presign must not call MinIO to discover the bucket region")

    monkeypatch.setattr(minio_storage, "Minio", fake_minio)
    monkeypatch.setattr(minio_storage.Minio, "_url_open", fail_url_open, raising=False)
    minio_storage._presign_client.cache_clear()
    try:
        url = minio_storage.presigned_get_url("k/doc.pdf", 15)
    finally:
        minio_storage._presign_client.cache_clear()

    assert endpoints == ["localhost:9000"]
    assert regions == [settings.minio_region]
    assert url.startswith(f"http://localhost:9000/{settings.minio_bucket}/k/doc.pdf?")

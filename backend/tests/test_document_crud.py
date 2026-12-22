import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from app.api.v1 import documents
from app.models.document import Document
from app.models.enums import DocumentStatus, UserRole
from app.schemas.document import DocumentUpdate
from fastapi import HTTPException
from pydantic import ValidationError

from tests.conftest import StatementSession

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _doc(index: int, **overrides) -> Document:
    defaults = dict(
        filename=f"doc{index}.pdf",
        storage_key=f"k/doc{index}.pdf",
        file_hash=f"hash{index}",
        size_bytes=100 + index,
        mime_type="application/pdf",
        status=DocumentStatus.ready,
        doc_type="law",
        doc_date=date(2026, 1, 1),
        uploaded_by=uuid.uuid4(),
        language="ru",
        chunk_count=0,
        page_count=None,
        error_message=None,
        created_at=BASE + timedelta(days=index),
        updated_at=BASE + timedelta(days=index),
        description="original description",
        jurisdiction="RU",
    )
    defaults.update(overrides)
    return Document(id=uuid.uuid4(), **defaults)


def _admin():
    return SimpleNamespace(id=uuid.uuid4(), role=UserRole.admin)


@pytest.mark.asyncio
async def test_list_documents_admin_filters_and_pagination() -> None:
    docs = [_doc(i) for i in range(5)]
    docs[0].status = DocumentStatus.pending
    docs[1].doc_type = "codex"
    docs[2].doc_date = date(2025, 5, 5)
    docs[3].doc_type = "codex"
    docs[3].status = DocumentStatus.failed
    db = StatementSession({Document: docs})

    page1 = await documents.list_documents(
        page=1, page_size=2, status_filter=None, doc_type=None, doc_date=None, db=db, _=_admin()
    )
    # created_at desc: newest (index 4) first
    assert [d.id for d in page1.items] == [docs[4].id, docs[3].id]
    assert (page1.total, page1.page, page1.page_size) == (5, 1, 2)

    page2 = await documents.list_documents(
        page=2, page_size=2, status_filter=None, doc_type=None, doc_date=None, db=db, _=_admin()
    )
    assert [d.id for d in page2.items] == [docs[2].id, docs[1].id]
    assert page2.total == 5

    by_status = await documents.list_documents(
        page=1,
        page_size=20,
        status_filter=DocumentStatus.pending,
        doc_type=None,
        doc_date=None,
        db=db,
        _=_admin(),
    )
    assert [d.id for d in by_status.items] == [docs[0].id]
    assert by_status.total == 1

    by_type = await documents.list_documents(
        page=1, page_size=20, doc_type="codex", status_filter=None, doc_date=None, db=db, _=_admin()
    )
    assert {d.id for d in by_type.items} == {docs[1].id, docs[3].id}
    assert by_type.total == 2

    by_date = await documents.list_documents(
        page=1,
        page_size=20,
        doc_date=date(2025, 5, 5),
        status_filter=None,
        doc_type=None,
        db=db,
        _=_admin(),
    )
    assert [d.id for d in by_date.items] == [docs[2].id]


@pytest.mark.asyncio
async def test_get_document_found_and_missing() -> None:
    doc = _doc(0)
    db = StatementSession({Document: [doc]})

    assert await documents.get_document(doc.id, db=db, _=_admin()) is doc
    with pytest.raises(HTTPException) as exc:
        await documents.get_document(uuid.uuid4(), db=db, _=_admin())
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_update_document_changes_only_set_fields() -> None:
    doc = _doc(0)
    db = StatementSession({Document: [doc]})

    await documents.update_document(
        doc.id, DocumentUpdate(description="new description"), db=db, _=_admin()
    )

    assert doc.description == "new description"
    assert db.commits == 1
    # unset fields keep their values (exclude_unset)
    assert doc.jurisdiction == "RU"
    assert doc.doc_type == "law"
    assert doc.filename == "doc0.pdf"


def test_document_update_rejects_explicit_null_language() -> None:
    with pytest.raises(ValidationError):
        DocumentUpdate.model_validate({"language": None})
    assert DocumentUpdate.model_validate({}).language is None


async def test_update_document_missing_is_404() -> None:
    db = StatementSession({Document: []})
    with pytest.raises(HTTPException) as exc:
        await documents.update_document(
            uuid.uuid4(), DocumentUpdate(description="x"), db=db, _=_admin()
        )
    assert exc.value.status_code == 404

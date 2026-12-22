import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.api.deps import get_current_user
from app.api.v1 import admin
from app.core.config import settings
from app.db.session import get_db
from app.main import app
from app.models.document import Document
from app.models.enums import DocumentStatus, UserRole
from app.models.user import User
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from tests.conftest import StatementSession


def _user(role: UserRole = UserRole.admin, **kwargs) -> User:
    return User(
        id=kwargs.pop("id", uuid.uuid4()),
        email=kwargs.pop("email", f"{uuid.uuid4()}@example.com"),
        first_name=kwargs.pop("first_name", "Test"),
        last_name=kwargs.pop("last_name", "User"),
        hashed_password="x",
        role=role,
        is_active=kwargs.pop("is_active", True),
        created_at=kwargs.pop("created_at", datetime.now(timezone.utc)),
        updated_at=kwargs.pop("updated_at", datetime.now(timezone.utc)),
        **kwargs,
    )


def _document(**kwargs) -> Document:
    return Document(
        id=kwargs.pop("id", uuid.uuid4()),
        filename=kwargs.pop("filename", "doc.pdf"),
        storage_key="k/doc.pdf",
        file_hash=uuid.uuid4().hex,
        size_bytes=1,
        mime_type="application/pdf",
        status=kwargs.pop("status", DocumentStatus.ready),
        uploaded_by=kwargs.pop("uploaded_by", uuid.uuid4()),
        **kwargs,
    )


class _Result:
    def __init__(self, *, rows=(), one=None, all_rows=None) -> None:
        self._rows = list(rows)
        self._one = one
        self._all_rows = list(all_rows) if all_rows is not None else None

    def scalar_one_or_none(self):
        return self._one

    def scalar_one(self):
        return self._one

    def scalars(self):
        return self

    def unique(self):
        return self

    def all(self):
        if self._all_rows is not None:
            return self._all_rows
        return list(self._rows)


class _FakeDb:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.added = []
        self.commits = 0
        self.refreshed = []

    async def execute(self, statement):
        return self.handler(statement)

    def add(self, instance):
        self.added.append(instance)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass

    async def refresh(self, instance):
        self.refreshed.append(instance)


def _enqueue_fake(monkeypatch, calls=None, *, error=False):
    calls = calls if calls is not None else []

    def delay(document_ids):
        calls.append(list(document_ids))
        if error:
            raise ConnectionError("broker down")

    monkeypatch.setattr(admin, "reindex_documents_task", SimpleNamespace(delay=delay))
    return calls


@pytest.fixture
def client_factory():
    def make(db, user) -> TestClient:
        async def fake_db():
            yield db

        async def fake_user():
            return user

        app.dependency_overrides[get_db] = fake_db
        app.dependency_overrides[get_current_user] = fake_user
        return TestClient(app)

    yield make
    app.dependency_overrides.clear()


def test_non_admin_gets_403_on_every_admin_endpoint(client_factory) -> None:
    user = _user(role=UserRole.user)
    calls: list[str] = []
    db = _FakeDb(lambda statement: calls.append(str(statement)) or _Result())
    client = client_factory(db, user)
    document_id = uuid.uuid4()
    user_id = uuid.uuid4()

    responses = [
        client.get("/api/v1/admin/users"),
        client.patch(f"/api/v1/admin/users/{user_id}", json={"role": "user"}),
        client.get("/api/v1/admin/stats"),
        client.get("/api/v1/admin/stats/costs"),
        client.get("/api/v1/admin/index/status"),
        client.post("/api/v1/admin/reindex", json={"document_ids": [str(document_id)]}),
    ]

    for response in responses:
        assert response.status_code == 403, response.text
        assert response.json()["detail"] == "Admin role required"
    assert calls == []


def test_admin_http_validation_errors(client_factory) -> None:
    user = _user(role=UserRole.admin)
    db = _FakeDb(lambda statement: _Result())
    client = client_factory(db, user)

    empty_reindex = client.post("/api/v1/admin/reindex", json={"document_ids": []})
    assert empty_reindex.status_code == 422

    reversed_dates = client.get("/api/v1/admin/stats/costs?date_from=2026-01-02&date_to=2026-01-01")
    assert reversed_dates.status_code == 400


def test_openapi_exports_admin_paths() -> None:
    paths = app.openapi()["paths"]
    for path in (
        "/api/v1/admin/users",
        "/api/v1/admin/users/{user_id}",
        "/api/v1/admin/stats",
        "/api/v1/admin/stats/costs",
        "/api/v1/admin/index/status",
        "/api/v1/admin/reindex",
    ):
        assert path in paths


@pytest.mark.asyncio
async def test_admin_list_users_returns_page() -> None:
    admin_user = _user(email="admin@example.com")
    users = [
        _user(email="a@example.com", first_name="Anna"),
        _user(email="b@example.com", first_name="Boris"),
    ]
    statements: list = []

    def handler(statement):
        statements.append(statement)
        if "count" in str(statement).lower():
            return _Result(one=len(users))
        return _Result(rows=users)

    db = _FakeDb(handler)
    response = await admin.list_users(page=1, page_size=20, search="anna", db=db, _=admin_user)

    assert response.total == 2
    assert [item.email for item in response.items] == ["a@example.com", "b@example.com"]
    assert response.page == 1 and response.page_size == 20
    sql = " ".join(str(statement) for statement in statements)
    assert "lower(users.email) LIKE '%' || lower(" in sql
    assert "lower(users.first_name) LIKE '%' || lower(" in sql
    assert "lower(users.last_name) LIKE '%' || lower(" in sql
    assert sql.count("ESCAPE '/'") >= 3
    assert "ORDER BY users.email" in sql


@pytest.mark.asyncio
async def test_admin_patch_user_updates_role_and_is_active() -> None:
    admin_user = _user(email="admin@example.com")
    target = _user(email="target@example.com", role=UserRole.user)
    db = StatementSession({User: [admin_user, target]})

    response = await admin.update_user(
        target.id,
        admin.AdminUserUpdate(role=UserRole.admin, is_active=False),
        db=db,
        _=admin_user,
    )

    assert target.role == UserRole.admin
    assert target.is_active is False
    assert response.email == "target@example.com"
    assert db.commits == 1


@pytest.mark.asyncio
async def test_admin_patch_missing_user_is_404() -> None:
    admin_user = _user(email="admin@example.com")
    db = StatementSession({User: [admin_user]})

    with pytest.raises(HTTPException) as exc:
        await admin.update_user(
            uuid.uuid4(),
            admin.AdminUserUpdate(role=UserRole.user),
            db=db,
            _=admin_user,
        )
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_admin_patch_last_admin_is_409() -> None:
    admin_user = _user(email="admin@example.com")
    db = StatementSession({User: [admin_user]})

    with pytest.raises(HTTPException) as exc:
        await admin.update_user(
            admin_user.id,
            admin.AdminUserUpdate(role=UserRole.user),
            db=db,
            _=admin_user,
        )
    assert exc.value.status_code == 409
    assert exc.value.detail == "Cannot remove the last active administrator"
    assert admin_user.role == UserRole.admin
    assert db.commits == 0


@pytest.mark.asyncio
async def test_admin_reindex_rejects_foreign_target_model(monkeypatch) -> None:
    calls = _enqueue_fake(monkeypatch)
    admin_user = _user(email="admin@example.com")
    db = StatementSession({Document: []})

    with pytest.raises(HTTPException) as exc:
        await admin.reindex_documents(
            admin.ReindexRequest(
                document_ids=[uuid.uuid4()],
                target_model="some-other-embedding-model",
            ),
            db=db,
            _=admin_user,
        )
    assert exc.value.status_code == 400
    assert exc.value.detail == "target_model is not the configured embedding model"
    assert calls == []


@pytest.mark.asyncio
async def test_admin_reindex_enqueues_each_document(monkeypatch) -> None:
    calls = _enqueue_fake(monkeypatch)
    admin_user = _user(email="admin@example.com")
    documents = [_document(), _document()]
    db = StatementSession({Document: documents})

    response = await admin.reindex_documents(
        admin.ReindexRequest(document_ids=[d.id for d in documents]),
        db=db,
        _=admin_user,
    )

    assert response.scheduled == [d.id for d in documents]
    assert calls == [[str(d.id) for d in documents]]
    assert all(d.status == DocumentStatus.ready for d in documents)


@pytest.mark.asyncio
async def test_admin_reindex_missing_document_is_404_with_list(monkeypatch) -> None:
    calls = _enqueue_fake(monkeypatch)
    admin_user = _user(email="admin@example.com")
    existing = _document()
    missing = uuid.uuid4()
    db = StatementSession({Document: [existing]})

    with pytest.raises(HTTPException) as exc:
        await admin.reindex_documents(
            admin.ReindexRequest(document_ids=[existing.id, missing]),
            db=db,
            _=admin_user,
        )
    assert exc.value.status_code == 404
    assert str(missing) in str(exc.value.detail)
    assert calls == []


def test_admin_reindex_rejects_empty_document_ids() -> None:
    with pytest.raises(ValidationError):
        admin.ReindexRequest(document_ids=[])


@pytest.mark.asyncio
async def test_admin_reindex_broker_error_is_503_and_keeps_status(monkeypatch) -> None:
    calls = _enqueue_fake(monkeypatch, error=True)
    admin_user = _user(email="admin@example.com")
    document = _document(status=DocumentStatus.pending)
    db = StatementSession({Document: [document]})

    with pytest.raises(HTTPException) as exc:
        await admin.reindex_documents(
            admin.ReindexRequest(document_ids=[document.id]),
            db=db,
            _=admin_user,
        )
    assert exc.value.status_code == 503
    assert exc.value.detail == "Indexing queue unavailable"
    assert document.status == DocumentStatus.pending
    assert calls == [[str(document.id)]]


@pytest.mark.asyncio
async def test_admin_patch_rejects_explicit_null() -> None:
    for payload in ({"is_active": None}, {"role": None}):
        with pytest.raises(ValidationError):
            admin.AdminUserUpdate.model_validate(payload)


@pytest.mark.asyncio
async def test_admin_reindex_publishes_one_batch(monkeypatch) -> None:
    calls = _enqueue_fake(monkeypatch)
    admin_user = _user(email="admin@example.com")
    documents = [_document(), _document()]
    db = StatementSession({Document: documents})

    await admin.reindex_documents(
        admin.ReindexRequest(document_ids=[d.id for d in documents]),
        db=db,
        _=admin_user,
    )

    assert calls == [[str(d.id) for d in documents]]


@pytest.mark.asyncio
async def test_admin_index_status_flags_stale_model_and_missing_row(monkeypatch) -> None:
    admin_user = _user(email="admin@example.com")

    async def fake_collection_problem():
        return None

    monkeypatch.setattr(admin.qdrant_store, "collection_schema_problem", fake_collection_problem)
    current_doc = _document(filename="current.pdf")
    stale_doc = _document(filename="stale.pdf", error_message="reindex failed")
    missing_doc = _document(
        filename="missing.pdf", status=DocumentStatus.pending, error_message="none"
    )
    now = datetime.now(timezone.utc)
    rows = [
        (
            current_doc,
            SimpleNamespace(
                embedding_model=settings.embedding_model,
                sparse_model=settings.sparse_model,
                qdrant_collection=settings.qdrant_collection,
                chunk_count=5,
                indexed_at=now,
            ),
        ),
        (
            stale_doc,
            SimpleNamespace(
                embedding_model="old-embedding-model",
                sparse_model=settings.sparse_model,
                qdrant_collection=settings.qdrant_collection,
                chunk_count=3,
                indexed_at=now,
            ),
        ),
        (missing_doc, None),
    ]
    statements: list = []
    db = _FakeDb(lambda statement: statements.append(statement) or _Result(all_rows=rows))

    response = await admin.get_index_status(db=db, _=admin_user)

    sql = str(statements[0])
    assert "LEFT OUTER JOIN document_index_status" in sql
    assert "document_index_status_1.is_current IS true" in sql
    assert response.current_model == settings.embedding_model
    assert response.current_sparse_model == settings.sparse_model
    assert response.current_collection == settings.qdrant_collection
    assert response.collection_problem is None
    assert response.total == 2
    by_id = {item.document_id: item for item in response.items}
    assert set(by_id) == {stale_doc.id, missing_doc.id}
    assert by_id[stale_doc.id].embedding_model == "old-embedding-model"
    assert by_id[stale_doc.id].chunk_count == 3
    assert by_id[stale_doc.id].error_message == "reindex failed"
    assert by_id[missing_doc.id].embedding_model is None
    assert by_id[missing_doc.id].sparse_model is None
    assert by_id[missing_doc.id].qdrant_collection is None
    assert by_id[missing_doc.id].chunk_count == 0
    assert by_id[missing_doc.id].indexed_at is None
    assert by_id[missing_doc.id].error_message == "none"


@pytest.mark.asyncio
async def test_admin_index_status_reports_collection_schema_problem(monkeypatch) -> None:
    admin_user = _user(email="admin@example.com")
    db = _FakeDb(lambda _statement: _Result(all_rows=[]))

    async def fake_collection_problem():
        return "Legacy Qdrant collection schema; drop or rename the collection and reindex"

    monkeypatch.setattr(admin.qdrant_store, "collection_schema_problem", fake_collection_problem)

    response = await admin.get_index_status(db=db, _=admin_user)

    assert response.collection_problem == (
        "Legacy Qdrant collection schema; drop or rename the collection and reindex"
    )
    assert response.total == 0


@pytest.mark.asyncio
async def test_admin_costs_rejects_reversed_dates() -> None:
    admin_user = _user(email="admin@example.com")
    db = _FakeDb(lambda statement: _Result())

    with pytest.raises(HTTPException) as exc:
        await admin.get_costs(
            date_from=date(2026, 1, 2), date_to=date(2026, 1, 1), db=db, _=admin_user
        )
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_admin_costs_aggregates_buckets() -> None:
    admin_user = _user(email="admin@example.com")
    statements: list = []
    responses = iter(
        [
            _Result(
                all_rows=[
                    ("unknown", "USD", Decimal("0.30"), 2),
                    ("model-a", "EUR", Decimal("1.10"), 1),
                ]
            ),
            _Result(all_rows=[(date(2026, 12, 20), "USD", Decimal("0.30"), 2)]),
            _Result(all_rows=[(uuid.uuid4(), "USD", Decimal("0.30"), 2)]),
            _Result(one=4),
        ]
    )

    def handler(statement):
        statements.append(statement)
        return next(responses)

    db = _FakeDb(handler)
    response = await admin.get_costs(
        date_from=date(2026, 12, 1), date_to=date(2026, 12, 20), db=db, _=admin_user
    )

    assert [bucket.model_dump() for bucket in response.by_model] == [
        {"key": "unknown", "currency": "USD", "total": Decimal("0.30"), "messages": 2},
        {"key": "model-a", "currency": "EUR", "total": Decimal("1.10"), "messages": 1},
    ]
    assert response.by_day[0].key == "2026-12-20"
    assert response.by_day[0].total == Decimal("0.30")
    assert response.by_user[0].messages == 2
    assert response.without_cost == 4
    sql = " ".join(str(statement) for statement in statements)
    assert "messages.role" in sql
    assert "messages.cost IS NOT NULL" in sql


@pytest.mark.asyncio
async def test_admin_stats_returns_aggregates() -> None:
    admin_user = _user(email="admin@example.com", is_active=True)
    statements: list = []
    responses = iter(
        [
            _Result(rows=[(DocumentStatus.ready, 3), (DocumentStatus.failed, 1)]),
            _Result(one=42),
            _Result(one=5),
            _Result(one=17),
            _Result(one=4),
        ]
    )

    def handler(statement):
        statements.append(statement)
        return next(responses)

    db = _FakeDb(handler)
    response = await admin.get_stats(db=db, _=admin_user)

    assert response.documents_by_status == {
        "pending": 0,
        "processing": 0,
        "ready": 3,
        "failed": 1,
    }
    assert response.chunks == 42
    assert response.chats == 5
    assert response.messages == 17
    assert response.active_users == 4

import os
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from app.api.v1 import admin
from app.core.config import settings
from app.db.base import Base
from app.models import Chat, Document, DocumentIndexStatus, Message, User
from app.models.enums import DocumentStatus, MessageRole, UserRole
from app.schemas.admin import AdminUserUpdate, ReindexRequest
from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL is not set")


@pytest_asyncio.fixture
async def session_factory():
    """Requires a migrated database (`alembic upgrade head`); only data is truncated."""
    engine = create_async_engine(TEST_DATABASE_URL)

    async with engine.connect() as conn:
        migrated = (await conn.execute(text("SELECT to_regclass('public.users')"))).scalar()
    if migrated is None:
        await engine.dispose()
        pytest.skip("TEST_DATABASE_URL is not migrated; run alembic upgrade head")

    async def truncate_all() -> None:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS citext"))
            tables = ", ".join(f'"{table.name}"' for table in Base.metadata.sorted_tables)
            await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))

    await truncate_all()
    try:
        yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        await truncate_all()
        await engine.dispose()


def _user(role: UserRole = UserRole.user, *, is_active: bool = True, **kwargs) -> User:
    return User(
        email=kwargs.pop("email", f"{uuid.uuid4()}@example.com"),
        first_name=kwargs.pop("first_name", "Test"),
        last_name=kwargs.pop("last_name", "User"),
        hashed_password="x",
        role=role,
        is_active=is_active,
        **kwargs,
    )


def _document(uploaded_by: uuid.UUID, **kwargs) -> Document:
    return Document(
        filename=kwargs.pop("filename", "doc.pdf"),
        storage_key=kwargs.pop("storage_key", f"{uuid.uuid4()}/doc.pdf"),
        file_hash=uuid.uuid4().hex,
        size_bytes=1,
        mime_type="application/pdf",
        status=kwargs.pop("status", DocumentStatus.ready),
        uploaded_by=uploaded_by,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_last_active_admin_cannot_be_demoted_or_deactivated(session_factory) -> None:
    async with session_factory() as session:
        admin_user = _user(UserRole.admin)
        session.add(admin_user)
        await session.commit()
        admin_id = admin_user.id

    async with session_factory() as session:
        with pytest.raises(HTTPException) as exc:
            await admin.update_user(
                admin_id, AdminUserUpdate(role=UserRole.user), db=session, _=admin_user
            )
        assert exc.value.status_code == 409
        assert exc.value.detail == "Cannot remove the last active administrator"

        with pytest.raises(HTTPException) as exc:
            await admin.update_user(
                admin_id, AdminUserUpdate(is_active=False), db=session, _=admin_user
            )
        assert exc.value.status_code == 409

    async with session_factory() as session:
        second = _user(UserRole.admin)
        session.add(second)
        await session.commit()

    async with session_factory() as session:
        result = await admin.update_user(
            admin_id, AdminUserUpdate(role=UserRole.user), db=session, _=admin_user
        )
        assert result.role == UserRole.user

    async with session_factory() as session:
        demoted = await session.get(User, admin_id)
        assert demoted.role == UserRole.user

    async with session_factory() as session:
        result = await admin.update_user(
            admin_id, AdminUserUpdate(is_active=False), db=session, _=admin_user
        )
        assert result.is_active is False


@pytest.mark.asyncio
async def test_concurrent_demotion_of_last_admin_keeps_one_admin(session_factory) -> None:
    import asyncio

    async with session_factory() as session:
        first = _user(UserRole.admin)
        second = _user(UserRole.admin)
        session.add_all([first, second])
        await session.commit()
        first_id, second_id = first.id, second.id

    async def demote(target_id: uuid.UUID, actor_id: uuid.UUID) -> int:
        async with session_factory() as session:
            actor = await session.get(User, actor_id)
            try:
                await admin.update_user(
                    target_id, AdminUserUpdate(role=UserRole.user), db=session, _=actor
                )
                return 200
            except HTTPException as exc:
                return exc.status_code

    results = await asyncio.gather(demote(first_id, second_id), demote(second_id, first_id))

    assert sorted(results) == [200, 409]
    async with session_factory() as session:
        remaining = await session.scalar(
            select(func.count())
            .select_from(User)
            .where(User.role == UserRole.admin, User.is_active.is_(True))
        )
        assert remaining == 1


@pytest.mark.asyncio
async def test_stats_groups_documents_by_status_and_counts_entities(session_factory) -> None:
    async with session_factory() as session:
        admin_user = _user(UserRole.admin)
        inactive = _user(is_active=False)
        session.add_all([admin_user, inactive])
        await session.flush()

        docs = [
            _document(admin_user.id, status=DocumentStatus.ready, chunk_count=3),
            _document(admin_user.id, status=DocumentStatus.ready, chunk_count=2),
            _document(admin_user.id, status=DocumentStatus.failed, chunk_count=0),
            _document(admin_user.id, status=DocumentStatus.pending, chunk_count=0),
        ]
        session.add_all(docs)
        await session.flush()

        chat = Chat(user_id=admin_user.id, title="chat")
        session.add(chat)
        await session.flush()

        user_message = Message(chat_id=chat.id, role=MessageRole.user, content="hi")
        session.add(user_message)
        await session.flush()
        session.add(
            Message(
                chat_id=chat.id,
                role=MessageRole.assistant,
                content="hello",
                parent_message_id=user_message.id,
            )
        )
        await session.commit()
        stats = await admin.get_stats(db=session, _=admin_user)

    assert stats.documents_by_status == {
        "pending": 1,
        "processing": 0,
        "ready": 2,
        "failed": 1,
    }
    assert stats.chunks == 5
    assert stats.chats == 1
    assert stats.messages == 2
    assert stats.active_users == 1


@pytest.mark.asyncio
async def test_costs_aggregates_by_model_day_and_user_with_two_currencies(
    session_factory,
) -> None:
    now = datetime.now(timezone.utc)
    today = now.date()
    async with session_factory() as session:
        admin_user = _user(UserRole.admin)
        other_user = _user()
        session.add_all([admin_user, other_user])
        await session.flush()

        chat_admin = Chat(user_id=admin_user.id, title="admin chat")
        chat_other = Chat(user_id=other_user.id, title="other chat")
        session.add_all([chat_admin, chat_other])
        await session.flush()

        user_message = Message(chat_id=chat_admin.id, role=MessageRole.user, content="q")
        session.add(user_message)
        await session.flush()

        session.add_all(
            [
                Message(
                    chat_id=chat_admin.id,
                    role=MessageRole.assistant,
                    content="a1",
                    parent_message_id=user_message.id,
                    variant_index=0,
                    model_name="model-a",
                    cost=Decimal("0.100000"),
                    cost_currency="USD",
                    created_at=now,
                ),
                Message(
                    chat_id=chat_admin.id,
                    role=MessageRole.assistant,
                    content="a2",
                    parent_message_id=user_message.id,
                    variant_index=1,
                    model_name="",
                    cost=Decimal("2.500000"),
                    cost_currency="EUR",
                    created_at=now,
                ),
                Message(
                    chat_id=chat_other.id,
                    role=MessageRole.assistant,
                    content="a3",
                    parent_message_id=user_message.id,
                    variant_index=2,
                    model_name="model-b",
                    cost=Decimal("0.200000"),
                    cost_currency="USD",
                    created_at=now,
                ),
                Message(
                    chat_id=chat_admin.id,
                    role=MessageRole.assistant,
                    content="a4",
                    parent_message_id=user_message.id,
                    variant_index=3,
                    model_name="model-a",
                    cost=None,
                    cost_currency=None,
                    created_at=now,
                ),
                Message(
                    chat_id=chat_admin.id,
                    role=MessageRole.user,
                    content="old",
                    created_at=now - timedelta(days=40),
                ),
            ]
        )
        await session.commit()

        costs = await admin.get_costs(
            date_from=today - timedelta(days=2), date_to=today, db=session, _=admin_user
        )

    by_model = {(bucket.key, bucket.currency): bucket for bucket in costs.by_model}
    assert set(by_model) == {
        ("model-a", "USD"),
        ("unknown", "EUR"),
        ("model-b", "USD"),
    }
    assert by_model[("model-a", "USD")].total == Decimal("0.100000")
    assert by_model[("unknown", "EUR")].total == Decimal("2.500000")
    assert by_model[("model-b", "USD")].messages == 1

    empty_model_bucket = next(bucket for bucket in costs.by_model if bucket.key == "unknown")
    assert empty_model_bucket.currency == "EUR"
    assert empty_model_bucket.total == Decimal("2.500000")

    assert len(costs.by_day) == 2
    day_totals = {(bucket.key, bucket.currency): bucket.total for bucket in costs.by_day}
    assert day_totals[(str(today), "USD")] == Decimal("0.300000")
    assert day_totals[(str(today), "EUR")] == Decimal("2.500000")

    by_user = {(bucket.key, bucket.currency): bucket for bucket in costs.by_user}
    assert set(by_user) == {
        (str(admin_user.id), "USD"),
        (str(admin_user.id), "EUR"),
        (str(other_user.id), "USD"),
    }
    assert by_user[(str(admin_user.id), "USD")].total == Decimal("0.100000")
    assert by_user[(str(admin_user.id), "EUR")].total == Decimal("2.500000")
    assert by_user[(str(other_user.id), "USD")].total == Decimal("0.200000")
    assert costs.without_cost == 1


@pytest.mark.asyncio
async def test_costs_defaults_to_last_30_days(session_factory) -> None:
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        admin_user = _user(UserRole.admin)
        session.add(admin_user)
        await session.flush()
        chat = Chat(user_id=admin_user.id, title="chat")
        session.add(chat)
        await session.flush()
        user_message = Message(chat_id=chat.id, role=MessageRole.user, content="q")
        session.add(user_message)
        await session.flush()
        session.add_all(
            [
                Message(
                    chat_id=chat.id,
                    role=MessageRole.assistant,
                    content="recent",
                    parent_message_id=user_message.id,
                    variant_index=0,
                    model_name="m",
                    cost=Decimal("1.0"),
                    cost_currency="USD",
                    created_at=now,
                ),
                Message(
                    chat_id=chat.id,
                    role=MessageRole.assistant,
                    content="old",
                    parent_message_id=user_message.id,
                    variant_index=1,
                    model_name="m",
                    cost=Decimal("5.0"),
                    cost_currency="USD",
                    created_at=now - timedelta(days=45),
                ),
            ]
        )
        await session.commit()

        costs = await admin.get_costs(date_from=None, date_to=None, db=session, _=admin_user)

    assert len(costs.by_model) == 1
    assert costs.by_model[0].total == Decimal("1.000000")


@pytest.mark.asyncio
async def test_index_status_uses_only_current_row_not_history(session_factory, monkeypatch) -> None:
    async def fake_collection_problem():
        return None

    monkeypatch.setattr(admin.qdrant_store, "collection_schema_problem", fake_collection_problem)
    async with session_factory() as session:
        admin_user = _user(UserRole.admin)
        session.add(admin_user)
        await session.flush()

        stale_doc = _document(admin_user.id, filename="stale.pdf", error_message="reindex failed")
        session.add(stale_doc)
        await session.flush()

        # Historical row with the current model plus a current row with an old
        # model: the document must appear exactly once, with the current row data.
        session.add_all(
            [
                DocumentIndexStatus(
                    document_id=stale_doc.id,
                    embedding_model=settings.embedding_model,
                    sparse_model=settings.sparse_model,
                    qdrant_collection="document_chunks_history",
                    chunk_count=9,
                    is_current=False,
                ),
                DocumentIndexStatus(
                    document_id=stale_doc.id,
                    embedding_model="old-embedding-model",
                    sparse_model=settings.sparse_model,
                    qdrant_collection=settings.qdrant_collection,
                    chunk_count=2,
                    is_current=True,
                ),
            ]
        )
        await session.commit()

        response = await admin.get_index_status(db=session, _=admin_user)

    assert response.total == 1
    item = response.items[0]
    assert item.document_id == stale_doc.id
    assert item.filename == "stale.pdf"
    assert item.embedding_model == "old-embedding-model"
    assert item.qdrant_collection == settings.qdrant_collection
    assert item.chunk_count == 2
    assert item.error_message == "reindex failed"


@pytest.mark.asyncio
async def test_index_status_reports_missing_and_old_model_and_all_current(
    session_factory, monkeypatch
) -> None:
    async def fake_collection_problem():
        return None

    monkeypatch.setattr(admin.qdrant_store, "collection_schema_problem", fake_collection_problem)
    async with session_factory() as session:
        admin_user = _user(UserRole.admin)
        session.add(admin_user)
        await session.flush()

        current_doc = _document(admin_user.id, filename="current.pdf")
        old_model_doc = _document(
            admin_user.id,
            filename="old-model.pdf",
            error_message="reindex failed",
        )
        old_sparse_doc = _document(admin_user.id, filename="old-sparse.pdf")
        old_collection_doc = _document(admin_user.id, filename="old-collection.pdf")
        missing_doc = _document(
            admin_user.id,
            filename="missing.pdf",
            status=DocumentStatus.pending,
        )
        session.add_all(
            [current_doc, old_model_doc, old_sparse_doc, old_collection_doc, missing_doc]
        )
        await session.flush()

        session.add_all(
            [
                DocumentIndexStatus(
                    document_id=current_doc.id,
                    embedding_model=settings.embedding_model,
                    sparse_model=settings.sparse_model,
                    qdrant_collection=settings.qdrant_collection,
                    chunk_count=4,
                    is_current=True,
                ),
                DocumentIndexStatus(
                    document_id=old_model_doc.id,
                    embedding_model="old-embedding-model",
                    sparse_model=settings.sparse_model,
                    qdrant_collection=settings.qdrant_collection,
                    chunk_count=3,
                    is_current=True,
                ),
                DocumentIndexStatus(
                    document_id=old_sparse_doc.id,
                    embedding_model=settings.embedding_model,
                    sparse_model="old-sparse-model",
                    qdrant_collection=settings.qdrant_collection,
                    chunk_count=2,
                    is_current=True,
                ),
                DocumentIndexStatus(
                    document_id=old_collection_doc.id,
                    embedding_model=settings.embedding_model,
                    sparse_model=settings.sparse_model,
                    qdrant_collection="old_collection",
                    chunk_count=1,
                    is_current=True,
                ),
            ]
        )
        await session.commit()

        response = await admin.get_index_status(db=session, _=admin_user)

    by_id = {item.document_id: item for item in response.items}
    assert set(by_id) == {
        old_model_doc.id,
        old_sparse_doc.id,
        old_collection_doc.id,
        missing_doc.id,
    }
    assert by_id[old_model_doc.id].embedding_model == "old-embedding-model"
    assert by_id[old_model_doc.id].sparse_model == settings.sparse_model
    assert by_id[old_model_doc.id].error_message == "reindex failed"
    assert by_id[old_sparse_doc.id].sparse_model == "old-sparse-model"
    assert by_id[old_collection_doc.id].qdrant_collection == "old_collection"
    assert by_id[missing_doc.id].embedding_model is None
    assert by_id[missing_doc.id].sparse_model is None
    assert by_id[missing_doc.id].qdrant_collection is None
    assert by_id[missing_doc.id].chunk_count == 0
    assert by_id[missing_doc.id].indexed_at is None
    assert response.total == 4


@pytest.mark.asyncio
async def test_reindex_does_not_change_status_until_task_runs(session_factory, monkeypatch) -> None:
    scheduled: list[str] = []
    monkeypatch.setattr(
        admin,
        "reindex_documents_task",
        type(
            "Task",
            (),
            {"delay": staticmethod(lambda document_ids: scheduled.extend(document_ids))},
        )(),
    )

    async with session_factory() as session:
        admin_user = _user(UserRole.admin)
        session.add(admin_user)
        await session.flush()
        document = _document(admin_user.id, status=DocumentStatus.ready, filename="reindex.pdf")
        session.add(document)
        await session.commit()
        document_id = document.id

    async with session_factory() as session:
        response = await admin.reindex_documents(
            ReindexRequest(document_ids=[document_id]), db=session, _=admin_user
        )

    assert response.scheduled == [document_id]
    assert scheduled == [str(document_id)]

    async with session_factory() as session:
        stored = await session.get(Document, document_id)
        assert stored.status == DocumentStatus.ready


@pytest.mark.asyncio
async def test_list_users_db_pagination_and_search(session_factory) -> None:
    async with session_factory() as session:
        admin_user = _user(UserRole.admin, email="admin@example.com")
        a = _user(email="anna@example.com", first_name="Анна", last_name="Иванова")
        b = _user(email="boris@example.com", first_name="Борис", last_name="Петров")
        session.add_all([admin_user, a, b])
        await session.commit()

        all_users = await admin.list_users(
            page=1, page_size=10, search=None, db=session, _=admin_user
        )
        assert all_users.total == 3
        assert [item.email for item in all_users.items] == [
            "admin@example.com",
            "anna@example.com",
            "boris@example.com",
        ]

        page2 = await admin.list_users(page=2, page_size=1, search=None, db=session, _=admin_user)
        assert page2.total == 3
        assert [item.email for item in page2.items] == ["anna@example.com"]

        found = await admin.list_users(
            page=1, page_size=10, search="иван", db=session, _=admin_user
        )
        assert found.total == 1
        assert found.items[0].email == "anna@example.com"

        found_email = await admin.list_users(
            page=1, page_size=10, search="BORIS", db=session, _=admin_user
        )
        assert found_email.total == 1
        assert found_email.items[0].email == "boris@example.com"

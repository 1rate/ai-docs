import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.api import deps
from app.api.deps import get_current_user
from app.core.config import settings
from app.db.session import get_db
from app.main import app
from app.models.chat import Chat, Message
from app.models.enums import MessageRole
from fastapi import HTTPException
from fastapi.testclient import TestClient


def _bind_value(clause, default: int) -> int:
    return default if clause is None else clause.value


class _FakeResult:
    def __init__(self, *, one=None, rows=()) -> None:
        self._one = one
        self._rows = list(rows)

    def scalar_one_or_none(self):
        return self._one

    def scalar_one(self):
        return self._one

    def scalars(self):
        return self

    def unique(self):
        return self

    def all(self):
        return self._rows


class _FakeSession:
    """AsyncSession stand-in; slices messages with the statement's own LIMIT/OFFSET."""

    def __init__(self, chat, messages=()) -> None:
        self.chat = chat
        self.messages = sorted(
            messages,
            key=lambda message: (message.created_at, message.id),
            reverse=True,
        )
        self.added = []
        self.commits = 0

    async def execute(self, statement):
        entity = statement.column_descriptions[0]["entity"]
        if entity is Chat:
            return _FakeResult(one=self.chat)
        if entity is Message:
            offset = _bind_value(statement._offset_clause, 0)
            limit = _bind_value(statement._limit_clause, len(self.messages))
            return _FakeResult(rows=self.messages[offset : offset + limit])
        return _FakeResult(one=len(self.messages))

    def add(self, instance) -> None:
        self.added.append(instance)

    async def commit(self) -> None:
        self.commits += 1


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


def test_get_chat_returns_404_for_foreign_chat(client_factory) -> None:
    user = SimpleNamespace(id=uuid.uuid4())

    response = client_factory(_FakeSession(chat=None), user).get(f"/api/v1/chats/{uuid.uuid4()}")

    assert response.status_code == 404
    assert response.json()["detail"] == "Chat not found"


def test_list_messages_paginates_newest_page_ascending(client_factory) -> None:
    user_id = uuid.uuid4()
    chat = SimpleNamespace(id=uuid.uuid4(), user_id=user_id)
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    messages = [
        SimpleNamespace(
            id=uuid.uuid4(),
            chat_id=chat.id,
            role=MessageRole.user,
            content=f"message {index}",
            created_at=base + timedelta(minutes=index),
        )
        for index in range(3)
    ]
    db = _FakeSession(chat=chat, messages=messages)
    client = client_factory(db, SimpleNamespace(id=user_id))

    first = client.get(f"/api/v1/chats/{chat.id}/messages", params={"page": 1, "page_size": 2})
    second = client.get(f"/api/v1/chats/{chat.id}/messages", params={"page": 2, "page_size": 2})

    assert first.status_code == 200
    body = first.json()
    assert (body["total"], body["page"], body["page_size"]) == (3, 1, 2)
    assert [item["id"] for item in body["items"]] == [str(messages[1].id), str(messages[2].id)]
    assert [item["id"] for item in second.json()["items"]] == [str(messages[0].id)]


def test_create_message_returns_503_without_llm_key(client_factory, monkeypatch) -> None:
    user_id = uuid.uuid4()
    chat = SimpleNamespace(id=uuid.uuid4(), user_id=user_id, title=None, last_message_at=None)
    db = _FakeSession(chat=chat)
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(deps, "enforce_rate_limit", AsyncMock())
    client = client_factory(db, SimpleNamespace(id=user_id))

    response = client.post(f"/api/v1/chats/{chat.id}/messages", json={"content": "hello"})

    assert response.status_code == 503
    assert "LLM_API_KEY" in response.json()["detail"]
    assert db.added == []
    assert db.commits == 0


def test_create_message_rate_limit_blocks_before_saving(client_factory, monkeypatch) -> None:
    user_id = uuid.uuid4()
    chat = SimpleNamespace(id=uuid.uuid4(), user_id=user_id, title=None, last_message_at=None)
    db = _FakeSession(chat=chat)
    monkeypatch.setattr(
        deps,
        "enforce_rate_limit",
        AsyncMock(side_effect=HTTPException(status_code=429)),
    )
    client = client_factory(db, SimpleNamespace(id=user_id))

    response = client.post(f"/api/v1/chats/{chat.id}/messages", json={"content": "hello"})

    assert response.status_code == 429
    assert db.added == []
    assert db.commits == 0

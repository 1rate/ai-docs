import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from app.api.v1 import chats
from app.core import tracing
from app.core.config import settings
from app.models.chat import Chat, Message
from app.models.enums import MessageRole
from app.schemas.message import MessageCreate, MessageTelemetry, RagCitation, RagResult
from app.services import rag

from tests.conftest import StatementSession


@pytest.fixture(autouse=True)
def _clear_langfuse_cache():
    tracing.get_langfuse.cache_clear()
    yield
    tracing.get_langfuse.cache_clear()


def _rag_result(**overrides) -> RagResult:
    base = {"answer": "ok", "citations": [], "telemetry": MessageTelemetry()}
    base.update(overrides)
    return RagResult(**base)


class FakeSpan:
    def __init__(self):
        self.updates = []

    def update(self, **kwargs):
        self.updates.append(kwargs)


class FakeSpanContext:
    def __init__(self, client):
        self.client = client

    def __enter__(self):
        self.client.active = True
        return self.client.span

    def __exit__(self, *exc):
        self.client.active = False
        return False


class FakeLangfuse:
    def __init__(self):
        self.span = FakeSpan()
        self.span_calls = []
        self.trace_id = "abc"
        self.active = False
        self.flushes = 0

    def start_as_current_span(self, **kwargs):
        self.span_calls.append(kwargs)
        return FakeSpanContext(self)

    def get_current_trace_id(self):
        # Like the real SDK: no trace id outside an active span.
        return self.trace_id if self.active else None

    def flush(self):
        self.flushes += 1


@pytest.mark.asyncio
async def test_answer_question_without_langfuse_keys_returns_no_trace_id(monkeypatch) -> None:
    monkeypatch.setattr(settings, "langfuse_public_key", "")
    monkeypatch.setattr(settings, "langfuse_secret_key", "")
    tracing.get_langfuse.cache_clear()

    async def fake_inner(db, *, chat_id, question, exclude_parent_message_id=None):
        return _rag_result()

    monkeypatch.setattr(rag, "_answer_question_inner", fake_inner)

    result = await rag.answer_question(object(), chat_id=uuid.uuid4(), question="q")

    assert result.answer == "ok"
    assert result.langfuse_trace_id is None


@pytest.mark.asyncio
async def test_answer_question_records_span_and_trace_id(monkeypatch) -> None:
    fake = FakeLangfuse()
    monkeypatch.setattr(settings, "langfuse_public_key", "pk")
    monkeypatch.setattr(settings, "langfuse_secret_key", "sk")
    tracing.get_langfuse.cache_clear()
    monkeypatch.setattr(tracing, "get_langfuse", lambda: fake)

    chunk_id = uuid.uuid4()
    citation = RagCitation(
        chunk_id=chunk_id,
        document_id=uuid.uuid4(),
        source_text="fragment",
    )

    async def fake_inner(db, *, chat_id, question, exclude_parent_message_id=None):
        return _rag_result(answer="ответ", citations=[citation])

    monkeypatch.setattr(rag, "_answer_question_inner", fake_inner)

    result = await rag.answer_question(object(), chat_id=uuid.uuid4(), question="вопрос")

    assert result.langfuse_trace_id == "abc"
    assert fake.span_calls == [{"name": "rag-answer", "input": {"question": "вопрос"}}]
    assert fake.span.updates == [{"output": {"answer": "ответ", "chunk_ids": [str(chunk_id)]}}]


def test_get_langfuse_uses_settings_and_caches(monkeypatch) -> None:
    created = []

    class FakeClient:
        def __init__(self, **kwargs):
            created.append(kwargs)

    monkeypatch.setattr(tracing, "Langfuse", FakeClient)
    monkeypatch.setattr(settings, "langfuse_public_key", "pk")
    monkeypatch.setattr(settings, "langfuse_secret_key", "sk")
    monkeypatch.setattr(settings, "langfuse_host", "http://lf:3001")
    tracing.get_langfuse.cache_clear()

    client = tracing.get_langfuse()

    assert isinstance(client, FakeClient)
    assert tracing.get_langfuse() is client
    assert created == [{"public_key": "pk", "secret_key": "sk", "host": "http://lf:3001"}]


def test_get_langfuse_disabled_returns_none(monkeypatch) -> None:
    monkeypatch.setattr(settings, "langfuse_public_key", "")
    monkeypatch.setattr(settings, "langfuse_secret_key", "")
    tracing.get_langfuse.cache_clear()

    assert tracing.get_langfuse() is None
    assert tracing.current_trace_id() is None


def test_flush_langfuse_flushes_cached_client_once(monkeypatch) -> None:
    fake = FakeLangfuse()
    monkeypatch.setattr(tracing, "get_langfuse", lambda: fake)

    tracing.flush_langfuse()

    assert fake.flushes == 1


def test_flush_langfuse_without_client_does_nothing(monkeypatch) -> None:
    monkeypatch.setattr(tracing, "get_langfuse", lambda: None)

    tracing.flush_langfuse()  # no client -> no flush call, no error


@pytest.mark.asyncio
async def test_create_message_persists_langfuse_trace_id(monkeypatch) -> None:
    user = SimpleNamespace(id=uuid.uuid4())
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    chat = Chat(
        id=uuid.uuid4(),
        user_id=user.id,
        title=None,
        is_archived=False,
        last_message_at=None,
        created_at=base,
        updated_at=base,
    )
    db = StatementSession({Chat: [chat], Message: []})
    monkeypatch.setattr(settings, "llm_api_key", "test-key")

    async def fake_stream(db_, *, chat_id, question, exclude_parent_message_id=None):
        result = _rag_result(langfuse_trace_id="trace-123")
        yield "token", result.answer

        yield "done", result

    monkeypatch.setattr(chats, "stream_answer_events", fake_stream)

    response = await chats.create_message(
        chat.id, MessageCreate(content="Вопрос"), db=db, user=user
    )
    events = []
    async for chunk in response.body_iterator:
        for block in (chunk.decode() if isinstance(chunk, bytes) else chunk).split("\n\n"):
            if not block.strip():
                continue
            lines = block.splitlines()
            events.append(
                (
                    lines[0].removeprefix("event: "),
                    json.loads(lines[1].removeprefix("data: ")),
                )
            )

    (assistant,) = [
        o for o in db.added if isinstance(o, Message) and o.role == MessageRole.assistant
    ]
    assert assistant.langfuse_trace_id == "trace-123"
    assert events[-1][0] == "done"

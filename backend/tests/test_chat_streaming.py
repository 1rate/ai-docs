import asyncio
import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from app.api.v1 import chats
from app.core.config import settings
from app.models.chat import Chat, Message
from app.models.citation import Citation
from app.models.enums import MessageRole
from app.schemas.message import MessageCreate, MessageTelemetry, RagCitation, RagResult
from app.services import rag
from app.services.llm import LlmCompletionError, StreamDone, StreamToken

from tests.conftest import StatementSession

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _user():
    return SimpleNamespace(id=uuid.uuid4())


def _chat(user_id) -> Chat:
    return Chat(
        id=uuid.uuid4(),
        user_id=user_id,
        title="chat",
        is_archived=False,
        last_message_at=None,
        created_at=BASE,
        updated_at=BASE,
    )


async def _consume(response) -> list[tuple[str, dict]]:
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
    return events


def _rag_result(*, trace_id=None) -> RagResult:
    return RagResult(
        answer="Ответ по документам",
        citations=[
            RagCitation(
                chunk_id=uuid.uuid4(),
                document_id=uuid.uuid4(),
                source_text="фрагмент",
                relevance_score=0.9,
                page_number=3,
                section_number="12",
                section_title="Оплата труда",
            )
        ],
        telemetry=MessageTelemetry(model_name="gpt-test", prompt_tokens=5, completion_tokens=3),
        langfuse_trace_id=trace_id,
    )


def _patch_stream(monkeypatch, *, error_after_token=None):
    async def fake_stream(db_, *, chat_id, question, exclude_parent_message_id=None):
        yield "token", "Ответ "
        if error_after_token is not None:
            raise error_after_token
        yield "token", "по документам"
        result = _rag_result(trace_id="trace-1")
        for citation in result.citations:
            yield "citation", citation
        yield "done", result

    monkeypatch.setattr(chats, "stream_answer_events", fake_stream)


@pytest.mark.asyncio
async def test_create_message_streams_tokens_then_citation_then_done(monkeypatch) -> None:
    user = _user()
    chat = _chat(user.id)
    db = StatementSession({Chat: [chat], Message: []})
    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    _patch_stream(monkeypatch)

    response = await chats.create_message(
        chat.id, MessageCreate(content="Вопрос"), db=db, user=user
    )
    events = await _consume(response)

    kinds = [kind for kind, _ in events]
    assert kinds[0] == "token"
    assert kinds[-3:] == ["token", "citation", "done"]
    assert "".join(d["content"] for k, d in events if k == "token") == "Ответ по документам"

    (assistant,) = [
        o for o in db.added if isinstance(o, Message) and o.role == MessageRole.assistant
    ]
    assert assistant.content == "Ответ по документам"
    assert assistant.langfuse_trace_id == "trace-1"
    (citation_row,) = [o for o in db.added if isinstance(o, Citation)]
    assert citation_row.message_id == assistant.id

    citation_event = next(d for k, d in events if k == "citation")
    assert citation_event["page_number"] == 3
    assert citation_event["section_number"] == "12"
    assert citation_event["section_title"] == "Оплата труда"
    assert events[-1][1]["message_id"] == str(assistant.id)
    assert events[-1][1]["langfuse_trace_id"] == "trace-1"


@pytest.mark.asyncio
async def test_error_after_first_token_sends_sse_error_and_saves_no_assistant(
    monkeypatch,
) -> None:
    user = _user()
    chat = _chat(user.id)
    db = StatementSession({Chat: [chat], Message: []})
    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    _patch_stream(monkeypatch, error_after_token=LlmCompletionError("LLM request failed: HTTP 500"))

    response = await chats.create_message(
        chat.id, MessageCreate(content="Вопрос"), db=db, user=user
    )
    events = await _consume(response)

    assert [kind for kind, _ in events] == ["token", "error"]
    assert "HTTP 500" in events[-1][1]["detail"]
    user_messages = [o for o in db.added if isinstance(o, Message) and o.role == MessageRole.user]
    assert len(user_messages) == 1  # user message stays
    assert not [o for o in db.added if isinstance(o, Message) and o.role == MessageRole.assistant]
    assert db.rollbacks >= 1


@pytest.mark.asyncio
async def test_unexpected_error_after_token_is_reported_without_leaking_details(
    monkeypatch,
) -> None:
    user = _user()
    chat = _chat(user.id)
    db = StatementSession({Chat: [chat], Message: []})
    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    _patch_stream(monkeypatch, error_after_token=ConnectionError("secret host"))

    response = await chats.create_message(
        chat.id, MessageCreate(content="Вопрос"), db=db, user=user
    )
    events = await _consume(response)

    assert [kind for kind, _ in events] == ["token", "error"]
    assert events[-1][1]["detail"] == "Unexpected error: ConnectionError"
    assert "secret host" not in events[-1][1]["detail"]


@pytest.mark.asyncio
async def test_client_cancellation_saves_no_assistant(monkeypatch) -> None:
    user = _user()
    chat = _chat(user.id)
    db = StatementSession({Chat: [chat], Message: []})
    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_stream(db_, *, chat_id, question, exclude_parent_message_id=None):
        yield "token", "часть"
        started.set()
        await release.wait()
        yield "done", _rag_result()

    monkeypatch.setattr(chats, "stream_answer_events", fake_stream)

    response = await chats.create_message(
        chat.id, MessageCreate(content="Вопрос"), db=db, user=user
    )
    iterator = response.body_iterator
    first = await iterator.__anext__()
    assert "часть" in (first.decode() if isinstance(first, bytes) else first)

    pending = asyncio.create_task(iterator.__anext__())
    await started.wait()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending

    assert db.commits == 1  # user question persisted before streaming
    assert db.rollbacks == 1
    assert [o.content for o in db.added if isinstance(o, Message)] == ["Вопрос"]
    assert not [o for o in db.added if isinstance(o, Message) and o.role == MessageRole.assistant]


@pytest.mark.asyncio
async def test_stream_answer_events_emits_tokens_citations_and_trace_id(monkeypatch) -> None:
    chunk_id = uuid.uuid4()
    document_id = uuid.uuid4()

    async def fake_prepare(db, *, chat_id, question, exclude_parent_message_id=None):
        return rag.PreparedAnswer(
            retrieved={
                chunk_id: {
                    "document_id": document_id,
                    "content": "текст",
                    "score": 0.5,
                    "page_number": 2,
                    "section_title": "Раздел",
                    "section_number": "12",
                    "char_start": 0,
                    "char_end": 4,
                }
            },
            user_prompt="prompt",
        )

    async def fake_stream(*, system_prompt, user_prompt):
        yield StreamToken(content='{"answer": "При')
        yield StreamToken(content='вет", "citations": [{"chunk_id": "')
        yield StreamToken(content=f'{chunk_id}", "source_text": "цитата"}}]}}')
        yield StreamDone(
            raw_request={"model": "actual-model", "stream": True},
            usage={"prompt_tokens": 5, "completion_tokens": 3},
            model_name="actual-model",
            cost=None,
            cost_currency=None,
        )

    monkeypatch.setattr(rag, "prepare_answer", fake_prepare)
    monkeypatch.setattr(rag, "stream_legal_answer", fake_stream)

    events = [
        event
        async for event in rag.stream_answer_events(
            object(), chat_id=uuid.uuid4(), question="вопрос"
        )
    ]

    kinds = [kind for kind, _ in events]
    tokens = "".join(data for kind, data in events if kind == "token")
    assert tokens == "Привет"
    assert kinds[-2:] == ["citation", "done"]
    citation = events[-2][1]
    assert citation.page_number == 2
    assert citation.section_number == "12"
    result = events[-1][1]
    assert result.answer == "Привет"
    assert result.telemetry.model_name == "actual-model"
    assert result.telemetry.prompt_tokens == 5
    assert result.telemetry.cost is None
    assert result.raw_request == {"model": "actual-model", "stream": True}
    # `done` is emitted after citations are complete.
    assert kinds.index("citation") == len(kinds) - 2


class _FakeSpan:
    def __init__(self):
        self.updates = []

    def update(self, **kwargs):
        self.updates.append(kwargs)


class _FakeSpanContext:
    def __init__(self, client):
        self.client = client

    def __enter__(self):
        self.client.active = True
        return self.client.span

    def __exit__(self, *exc):
        self.client.active = False
        return False


class _FakeLangfuse:
    def __init__(self):
        self.span = _FakeSpan()
        self.active = False
        self.span_calls = []

    def start_as_current_span(self, **kwargs):
        self.span_calls.append(kwargs)
        return _FakeSpanContext(self)

    def get_current_trace_id(self):
        return "trace-abc" if self.active else None


@pytest.mark.asyncio
async def test_stream_answer_events_sets_trace_id_inside_active_span(monkeypatch) -> None:
    fake = _FakeLangfuse()
    monkeypatch.setattr(rag.tracing, "langfuse_enabled", lambda: True)
    monkeypatch.setattr(rag.tracing, "get_langfuse", lambda: fake)

    async def fake_inner(db, *, chat_id, question, exclude_parent_message_id=None):
        result = _rag_result()
        yield "token", result.answer
        yield "done", result

    monkeypatch.setattr(rag, "_stream_answer_inner", fake_inner)

    events = [
        event
        async for event in rag.stream_answer_events(object(), chat_id=uuid.uuid4(), question="q")
    ]

    assert fake.span_calls == [{"name": "rag-answer", "input": {"question": "q"}}]
    assert fake.span.updates[0]["output"]["answer"] == "Ответ по документам"
    result = events[-1][1]
    assert result.langfuse_trace_id == "trace-abc"

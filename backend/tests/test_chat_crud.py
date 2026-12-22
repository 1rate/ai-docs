import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.api.v1 import chats
from app.core.config import settings
from app.models.chat import Chat, Message
from app.models.citation import Citation
from app.models.enums import MessageRole
from app.schemas.chat import ChatCreate, ChatUpdate
from app.schemas.message import MessageCreate, MessageTelemetry, RagCitation
from app.services.llm import LlmCompletionError
from fastapi import HTTPException
from pydantic import ValidationError

from tests.conftest import StatementSession

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _user(**overrides):
    base = {"id": uuid.uuid4()}
    base.update(overrides)
    return SimpleNamespace(**base)


def _chat(user_id, *, index=0, title="chat", **overrides) -> Chat:
    base = dict(
        user_id=user_id,
        title=title,
        is_archived=False,
        last_message_at=None,
        created_at=BASE + timedelta(days=index),
        updated_at=BASE + timedelta(days=index),
    )
    base.update(overrides)
    return Chat(id=uuid.uuid4(), **base)


def _message(chat_id, *, index=0, role=MessageRole.user, content=None, **overrides) -> Message:
    base = dict(
        chat_id=chat_id,
        role=role,
        content=content if content is not None else f"message {index}",
        variant_index=0,
        created_at=BASE + timedelta(minutes=index),
        citations=[],
    )
    base.update(overrides)
    return Message(id=uuid.uuid4(), **base)


# --- C1 on a statement-executing fake: removing the user_id filter from
# _get_owned_chat must fail these (the old fake returned chat=None regardless).


@pytest.mark.asyncio
async def test_foreign_chat_is_404_on_all_endpoints() -> None:
    owner, stranger = _user(), _user()
    chat = _chat(owner.id)
    db = StatementSession({Chat: [chat], Message: []})

    calls = [
        lambda: chats.get_chat(chat.id, db=db, user=stranger),
        lambda: chats.update_chat(chat.id, ChatUpdate(title="x"), db=db, user=stranger),
        lambda: chats.delete_chat(chat.id, db=db, user=stranger),
        lambda: chats.list_messages(chat.id, page=1, page_size=10, db=db, user=stranger),
        lambda: chats.create_message(chat.id, MessageCreate(content="hi"), db=db, user=stranger),
    ]
    for call in calls:
        with pytest.raises(HTTPException) as exc:
            await call()
        assert exc.value.status_code == 404

    # and the owner still reaches it
    assert await chats.get_chat(chat.id, db=db, user=owner) is chat


# --- C2/C3 -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_chat_normalizes_title() -> None:
    db = StatementSession({Chat: []})
    user = _user()

    blank = await chats.create_chat(ChatCreate(title="   "), db=db, user=user)
    assert blank.title is None
    titled = await chats.create_chat(ChatCreate(title="  Мой чат  "), db=db, user=user)
    assert titled.title == "Мой чат"
    assert titled.user_id == user.id


def test_chat_update_rejects_explicit_null_is_archived() -> None:
    with pytest.raises(ValidationError):
        ChatUpdate.model_validate({"is_archived": None})
    assert ChatUpdate.model_validate({}).is_archived is None


async def test_update_chat_exclude_unset_and_title_normalization() -> None:
    user = _user()
    chat = _chat(user.id, title="старый", is_archived=False)
    db = StatementSession({Chat: [chat]})

    await chats.update_chat(chat.id, ChatUpdate(title="  "), db=db, user=user)
    assert chat.title is None
    assert chat.is_archived is False  # unset field untouched

    await chats.update_chat(chat.id, ChatUpdate(is_archived=True), db=db, user=user)
    assert chat.is_archived is True
    assert chat.title is None  # still untouched by the second patch


@pytest.mark.asyncio
async def test_list_chats_only_own_archived_filter_order_pagination() -> None:
    me, other = _user(), _user()
    mine = [
        _chat(me.id, index=0, last_message_at=BASE + timedelta(days=1)),
        _chat(me.id, index=1, last_message_at=None),
        _chat(me.id, index=2, last_message_at=BASE + timedelta(days=5), is_archived=True),
        _chat(me.id, index=3, last_message_at=BASE + timedelta(days=3)),
    ]
    theirs = [_chat(other.id, index=9, last_message_at=BASE + timedelta(days=9))]
    db = StatementSession({Chat: mine + theirs})

    page1 = await chats.list_chats(page=1, page_size=2, archived=None, db=db, user=me)
    assert page1.total == 4
    # last_message_at desc, nulls last: day5 archived, day3, day1, None
    assert [c.id for c in page1.items] == [mine[2].id, mine[3].id]

    page2 = await chats.list_chats(page=2, page_size=2, archived=None, db=db, user=me)
    assert [c.id for c in page2.items] == [mine[0].id, mine[1].id]

    archived = await chats.list_chats(page=1, page_size=10, archived=True, db=db, user=me)
    assert [c.id for c in archived.items] == [mine[2].id]

    active = await chats.list_chats(page=1, page_size=10, archived=False, db=db, user=me)
    assert active.total == 3
    assert all(c.user_id == me.id for c in active.items)


@pytest.mark.asyncio
async def test_delete_chat_removes_row() -> None:
    user = _user()
    chat = _chat(user.id)
    db = StatementSession({Chat: [chat]})

    await chats.delete_chat(chat.id, db=db, user=user)

    assert chat in db.deleted
    with pytest.raises(HTTPException):
        await chats.get_chat(chat.id, db=db, user=user)


# --- C4 ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_messages_newest_page_ascending_with_citations() -> None:
    user = _user()
    chat = _chat(user.id)
    messages = [_message(chat.id, index=i) for i in range(5)]
    citation = Citation(
        id=uuid.uuid4(),
        message_id=messages[-1].id,
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        source_text="цитата",
        relevance_score=0.7,
        position=0,
        created_at=BASE,
    )
    # NOTE: pre-attached because StatementSession doesn't run selectinload;
    # the real-PG owner+citations path is covered in test_chat_isolation_db.
    messages[-1].citations = [citation]
    db = StatementSession({Chat: [chat], Message: messages})

    first = await chats.list_messages(chat.id, page=1, page_size=2, db=db, user=user)
    assert first.total == 5
    assert [m.id for m in first.items] == [messages[3].id, messages[4].id]
    assert [c.source_text for c in first.items[-1].citations] == ["цитата"]

    last = await chats.list_messages(chat.id, page=3, page_size=2, db=db, user=user)
    assert [m.id for m in last.items] == [messages[0].id]


# --- C5/C11/C12/C13 ------------------------------------------------------------


async def _consume(response) -> list[tuple[str, dict]]:
    events = []
    async for chunk in response.body_iterator:
        for block in (chunk.decode() if isinstance(chunk, bytes) else chunk).split("\n\n"):
            if not block.strip():
                continue
            lines = block.splitlines()
            event = lines[0].removeprefix("event: ")
            data = json.loads(lines[1].removeprefix("data: "))
            events.append((event, data))
    return events


def _patch_stream(monkeypatch, result):
    async def fake_stream(db_, *, chat_id, question, exclude_parent_message_id=None):
        for part in ("Ответ ", "по документам"):
            yield "token", part
        for citation in result.citations:
            yield "citation", citation
        yield "done", result

    monkeypatch.setattr(chats, "stream_answer_events", fake_stream)


def _patch_stream_error(monkeypatch, error):
    async def fake_stream(db_, *, chat_id, question, exclude_parent_message_id=None):
        raise error
        yield  # pragma: no cover

    monkeypatch.setattr(chats, "stream_answer_events", fake_stream)


@pytest.mark.asyncio
async def test_create_message_whitespace_is_400_before_llm(monkeypatch) -> None:
    user = _user()
    chat = _chat(user.id, title=None)
    db = StatementSession({Chat: [chat], Message: []})
    monkeypatch.setattr(settings, "llm_api_key", "test-key")

    with pytest.raises(HTTPException) as exc:
        await chats.create_message(chat.id, MessageCreate(content="   "), db=db, user=user)
    assert exc.value.status_code == 400
    assert db.added == []


def _rag_result(*, cost=None, cost_currency=None):
    chunk_id = uuid.uuid4()
    document_id = uuid.uuid4()
    return SimpleNamespace(
        answer="Ответ по документам",
        citations=[
            RagCitation(
                chunk_id=chunk_id,
                document_id=document_id,
                source_text="фрагмент",
                relevance_score=0.9,
                page_number=2,
                section_number="12",
                section_title="Оплата труда",
            )
        ],
        telemetry=MessageTelemetry(
            model_name="gpt-test",
            prompt_tokens=11,
            completion_tokens=7,
            latency_ms=42,
            cost=cost,
            cost_currency=cost_currency,
        ),
        raw_request={"model": "gpt-test"},
        raw_response={"id": "resp-1"},
        langfuse_trace_id=None,
    )


@pytest.mark.asyncio
async def test_create_message_success_persists_and_streams_in_order(monkeypatch) -> None:
    user = _user()
    chat = _chat(user.id, title=None, last_message_at=None)
    db = StatementSession({Chat: [chat], Message: []})
    monkeypatch.setattr(settings, "llm_api_key", "test-key")

    _patch_stream(monkeypatch, _rag_result())

    response = await chats.create_message(
        chat.id, MessageCreate(content="  Вопрос про аренду  "), db=db, user=user
    )
    events = await _consume(response)
    kinds = [kind for kind, _data in events]

    # C13: token* -> citation* -> done, in that order.
    assert kinds[0] == "token"
    assert kinds[-2:] == ["citation", "done"]
    # Token contents actually reconstruct the answer (review finding).
    assert "".join(d["content"] for k, d in events if k == "token") == "Ответ по документам"

    user_messages = [o for o in db.added if isinstance(o, Message) and o.role == MessageRole.user]
    assistants = [o for o in db.added if isinstance(o, Message) and o.role == MessageRole.assistant]
    (user_message,) = user_messages
    (assistant,) = assistants
    # C5: stripped content, autotitle from first message, last_message_at set.
    assert user_message.content == "Вопрос про аренду"
    assert chat.title == "Вопрос про аренду"
    assert chat.last_message_at is not None
    # C12: parent link, telemetry/raw persisted, citation positions in order.
    assert assistant.parent_message_id == user_message.id
    assert (assistant.model_name, assistant.prompt_tokens, assistant.completion_tokens) == (
        "gpt-test",
        11,
        7,
    )
    assert assistant.raw_request == {"model": "gpt-test"}
    assert assistant.raw_response == {"id": "resp-1"}
    assert assistant.langfuse_trace_id is None
    citations = [o for o in db.added if isinstance(o, Citation)]
    assert [c.position for c in citations] == [0]
    assert citations[0].message_id == assistant.id
    assert str(citations[0].chunk_id) == events[-2][1]["chunk_id"]
    assert events[-2][1]["page_number"] == 2
    assert events[-2][1]["section_number"] == "12"
    assert events[-2][1]["section_title"] == "Оплата труда"

    done = events[-1][1]
    assert done["user_message_id"] == str(user_message.id)
    assert done["message_id"] == str(assistant.id)
    assert done["telemetry"]["prompt_tokens"] == 11


@pytest.mark.asyncio
async def test_create_message_persists_cost_and_currency(monkeypatch) -> None:
    user = _user()
    chat = _chat(user.id, title=None, last_message_at=None)
    db = StatementSession({Chat: [chat], Message: []})
    monkeypatch.setattr(settings, "llm_api_key", "test-key")

    _patch_stream(monkeypatch, _rag_result(cost=Decimal("0.000214"), cost_currency="USD"))

    response = await chats.create_message(
        chat.id, MessageCreate(content="Вопрос"), db=db, user=user
    )
    events = await _consume(response)

    (assistant,) = [
        o for o in db.added if isinstance(o, Message) and o.role == MessageRole.assistant
    ]
    assert assistant.cost == Decimal("0.000214")
    assert assistant.cost_currency == "USD"
    done = events[-1][1]
    assert done["telemetry"]["cost"] == "0.000214"
    assert done["telemetry"]["cost_currency"] == "USD"


@pytest.mark.asyncio
async def test_create_message_without_cost_saves_no_currency(monkeypatch) -> None:
    user = _user()
    chat = _chat(user.id, title=None, last_message_at=None)
    db = StatementSession({Chat: [chat], Message: []})
    monkeypatch.setattr(settings, "llm_api_key", "test-key")

    _patch_stream(monkeypatch, _rag_result())

    response = await chats.create_message(
        chat.id, MessageCreate(content="Вопрос"), db=db, user=user
    )
    events = await _consume(response)

    (assistant,) = [
        o for o in db.added if isinstance(o, Message) and o.role == MessageRole.assistant
    ]
    assert assistant.cost is None
    assert assistant.cost_currency is None
    done = events[-1][1]
    assert done["telemetry"]["cost"] is None
    assert done["telemetry"]["cost_currency"] is None


@pytest.mark.asyncio
async def test_create_message_llm_error_saves_user_message_no_assistant(monkeypatch) -> None:
    user = _user()
    chat = _chat(user.id, title=None)
    db = StatementSession({Chat: [chat], Message: []})
    monkeypatch.setattr(settings, "llm_api_key", "test-key")

    _patch_stream_error(monkeypatch, LlmCompletionError("LLM request failed: HTTP 500"))

    response = await chats.create_message(
        chat.id, MessageCreate(content="Вопрос"), db=db, user=user
    )
    events = await _consume(response)

    # C11: single error event carrying the saved user message id; no partial assistant.
    assert [kind for kind, _ in events] == ["error"]
    (user_message,) = [o for o in db.added if isinstance(o, Message)]
    assert user_message.role == MessageRole.user
    assert events[0][1]["user_message_id"] == str(user_message.id)
    assert "HTTP 500" in events[0][1]["detail"]
    assert db.rollbacks >= 1  # rollback happened after capturing the id (audit #32)

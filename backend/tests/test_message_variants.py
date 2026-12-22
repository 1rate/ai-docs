import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from app.api.v1 import chats
from app.core.config import settings
from app.models.chat import Chat, Message
from app.models.enums import MessageRole
from app.schemas.message import MessageTelemetry, RagCitation, RagResult
from app.services import rag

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


def _message(
    chat_id, *, role=MessageRole.user, content="вопрос", parent_id=None, variant=0, index=0
) -> Message:
    return Message(
        id=uuid.uuid4(),
        chat_id=chat_id,
        role=role,
        content=content,
        parent_message_id=parent_id,
        variant_index=variant,
        created_at=BASE + timedelta(minutes=index),
        citations=[],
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


def _rag_result(answer="ответ-v1") -> RagResult:
    return RagResult(
        answer=answer,
        citations=[
            RagCitation(
                chunk_id=uuid.uuid4(),
                document_id=uuid.uuid4(),
                source_text="фрагмент",
                relevance_score=0.5,
                page_number=1,
            )
        ],
        telemetry=MessageTelemetry(model_name="gpt-test", prompt_tokens=5, completion_tokens=3),
        langfuse_trace_id="trace-regen",
    )


class _ConstraintError(Exception):
    constraint_name: str | None = None


class _FakeDb:
    """Answers the queries `_get_owned_chat` and `_next_variant_index` run and records writes."""

    def __init__(self, messages: list[Message], chats: list[Chat] | None = None):
        self.messages = {message.id: message for message in messages}
        self.chats = {chat.id: chat for chat in (chats or [])}
        self.added: list = []
        self.commits = 0
        self.commit_attempts = 0
        self.rollbacks = 0
        self.flushes = 0
        self.fail_commits = 0
        self.commit_error: Exception | None = None

    async def get(self, _model, ident):
        return self.messages.get(ident)

    async def execute(self, statement):
        params = statement.compile().params
        sql = str(statement)
        if "FROM chats" in sql:
            chat = self.chats.get(params.get("id_1"))
            requester = params.get("user_id_1")
            if chat is not None and requester is not None and chat.user_id != requester:
                chat = None

            class ChatResult:
                def scalar_one_or_none(self):
                    return chat

            return ChatResult()
        if "max(" in sql:
            parent_id = next(
                value
                for key, value in params.items()
                if "parent_message_id" in key and isinstance(value, uuid.UUID)
            )
            variants = [
                m.variant_index for m in self.messages.values() if m.parent_message_id == parent_id
            ]
            max_variant = max(variants) if variants else -1

            class MaxResult:
                def scalar_one(self):
                    return max_variant

            return MaxResult()
        ident = next(
            value for key, value in params.items() if "id" in key and isinstance(value, uuid.UUID)
        )
        message = self.messages.get(ident)

        class RowResult:
            def scalar_one_or_none(self):
                return message

        return RowResult()

    def add(self, instance) -> None:
        self.added.append(instance)
        if isinstance(instance, Message) and instance.id is not None:
            self.messages[instance.id] = instance

    async def flush(self) -> None:
        self.flushes += 1

    async def commit(self) -> None:
        if self.added:
            self.commit_attempts += 1
        if self.commit_error is not None and self.added:
            raise self.commit_error
        if self.fail_commits and self.added:
            self.fail_commits -= 1
            from sqlalchemy.exc import IntegrityError

            orig = _ConstraintError("duplicate")
            orig.constraint_name = "uq_messages_parent_variant"
            raise IntegrityError("INSERT INTO messages", {}, orig)
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1
        self.added.clear()

    async def refresh(self, _instance) -> None:
        return None


@pytest.mark.asyncio
async def test_regenerate_creates_second_variant_with_own_citations(monkeypatch) -> None:
    user = _user()
    chat = _chat(user.id)
    parent = _message(chat.id, content="вопрос", index=0)
    first = _message(
        chat.id, role=MessageRole.assistant, content="ответ-v1", parent_id=parent.id, index=1
    )
    db = _FakeDb([parent, first], [chat])
    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    prompts: list[str] = []

    async def fake_prepare(db_, *, chat_id, question, exclude_parent_message_id=None):
        history = await rag._load_history(
            db_,
            chat_id=chat_id,
            limit=settings.chat_history_limit,
            exclude_parent_message_id=exclude_parent_message_id,
        )
        prompts.append("\n".join(m.content for m in history))
        return rag.PreparedAnswer(retrieved={}, user_prompt=question)

    async def fake_stream(db_, *, chat_id, question, exclude_parent_message_id=None):
        await fake_prepare(
            db_,
            chat_id=chat_id,
            question=question,
            exclude_parent_message_id=exclude_parent_message_id,
        )
        result = _rag_result("ответ-v2")
        yield "token", result.answer
        for citation in result.citations:
            yield "citation", citation
        yield "done", result

    monkeypatch.setattr(rag, "prepare_answer", fake_prepare)
    monkeypatch.setattr(chats, "stream_answer_events", fake_stream)
    # history comes from the real chat history fake: give the DB the parent only
    monkeypatch.setattr(rag, "_load_history", _fake_load_history)

    response = await chats.regenerate_message(chat.id, first.id, db=db, user=user)
    events = await _consume(response)

    assistants = [o for o in db.added if isinstance(o, Message) and o.role == MessageRole.assistant]
    assert len(assistants) == 1
    regenerated = assistants[0]
    assert regenerated.parent_message_id == parent.id
    assert regenerated.variant_index == 1
    assert regenerated.content == "ответ-v2"
    assert regenerated.langfuse_trace_id == "trace-regen"
    assert events[-1][0] == "done"
    assert events[-1][1]["langfuse_trace_id"] == "trace-regen"

    # History for regeneration excludes the excluded assistant variant.
    assert len(prompts) == 1
    assert "ответ-v1" not in prompts[0]


async def _fake_load_history(db, *, chat_id, limit, exclude_parent_message_id=None):
    # Mirrors rag._load_history over the fake DB rows.
    messages = sorted(db.messages.values(), key=lambda m: m.created_at, reverse=True)
    chosen = []
    seen_parents = set()
    for message in messages:
        if exclude_parent_message_id is not None and (
            message.parent_message_id == exclude_parent_message_id
        ):
            continue
        key = (
            ("parent", message.parent_message_id)
            if message.parent_message_id is not None
            else ("message", message.id)
        )
        if key in seen_parents:
            continue
        seen_parents.add(key)
        chosen.append(message)
        if len(chosen) == limit:
            break
    chosen.reverse()
    return chosen


@pytest.mark.asyncio
async def test_normal_create_message_history_keeps_previous_assistant(monkeypatch) -> None:
    user = _user()
    chat = _chat(user.id)
    parent = _message(chat.id, content="вопрос 1", index=0)
    previous = _message(
        chat.id, role=MessageRole.assistant, content="ответ-v1", parent_id=parent.id, index=1
    )
    current = _message(chat.id, content="вопрос 2", index=2)
    db = _FakeDb([parent, previous, current], [chat])
    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    prompts: list[str] = []

    async def fake_prepare(db_, *, chat_id, question, exclude_parent_message_id=None):
        history = await rag._load_history(
            db_,
            chat_id=chat_id,
            limit=settings.chat_history_limit,
            exclude_parent_message_id=exclude_parent_message_id,
        )
        prompts.append("\n".join(m.content for m in history))
        return rag.PreparedAnswer(retrieved={}, user_prompt=question)

    async def fake_stream(db_, *, chat_id, question, exclude_parent_message_id=None):
        await fake_prepare(
            db_,
            chat_id=chat_id,
            question=question,
            exclude_parent_message_id=exclude_parent_message_id,
        )
        result = _rag_result("ответ-v2")
        yield "token", result.answer
        yield "done", result

    monkeypatch.setattr(rag, "prepare_answer", fake_prepare)
    monkeypatch.setattr(chats, "stream_answer_events", fake_stream)
    monkeypatch.setattr(rag, "_load_history", _fake_load_history)

    response = await chats.create_message(
        chat.id, chats.MessageCreate(content="вопрос 2"), db=db, user=user
    )
    await _consume(response)

    assert len(prompts) == 1
    assert "ответ-v1" in prompts[0]


@pytest.mark.asyncio
async def test_regenerate_rejects_foreign_chat(monkeypatch) -> None:
    owner = _user()
    stranger = _user()
    chat = _chat(owner.id)
    parent = _message(chat.id, content="вопрос")
    first = _message(
        chat.id, role=MessageRole.assistant, content="ответ", parent_id=parent.id, index=1
    )
    db = _FakeDb([parent, first], [chat])
    monkeypatch.setattr(settings, "llm_api_key", "test-key")

    with pytest.raises(Exception) as exc:
        await chats.regenerate_message(chat.id, first.id, db=db, user=stranger)

    assert getattr(exc.value, "status_code", None) == 404


@pytest.mark.asyncio
async def test_regenerate_rejects_user_message(monkeypatch) -> None:
    user = _user()
    chat = _chat(user.id)
    parent = _message(chat.id, content="вопрос")
    db = _FakeDb([parent], [chat])
    monkeypatch.setattr(settings, "llm_api_key", "test-key")

    with pytest.raises(Exception) as exc:
        await chats.regenerate_message(chat.id, parent.id, db=db, user=user)

    assert getattr(exc.value, "status_code", None) == 400


@pytest.mark.asyncio
async def test_list_messages_returns_both_variants() -> None:
    user = _user()
    chat = _chat(user.id)
    parent = _message(chat.id, content="вопрос", index=0)
    v0 = _message(
        chat.id,
        role=MessageRole.assistant,
        content="ответ-1",
        parent_id=parent.id,
        variant=0,
        index=1,
    )
    v1 = _message(
        chat.id,
        role=MessageRole.assistant,
        content="ответ-2",
        parent_id=parent.id,
        variant=1,
        index=2,
    )
    db = StatementSession({Chat: [chat], Message: [parent, v0, v1]})

    response = await chats.list_messages(chat.id, page=1, page_size=10, db=db, user=user)

    variants = [
        (m.parent_message_id, m.variant_index)
        for m in response.items
        if m.role == MessageRole.assistant
    ]
    assert variants == [(parent.id, 0), (parent.id, 1)]


@pytest.mark.asyncio
async def test_regenerate_retries_variant_allocation_on_integrity_error(monkeypatch) -> None:
    user = _user()
    chat = _chat(user.id)
    parent = _message(chat.id, content="вопрос", index=0)
    first = _message(
        chat.id, role=MessageRole.assistant, content="ответ-v1", parent_id=parent.id, index=1
    )
    db = _FakeDb([parent, first], [chat])
    db.fail_commits = 1
    monkeypatch.setattr(settings, "llm_api_key", "test-key")

    async def fake_prepare(db_, *, chat_id, question, exclude_parent_message_id=None):
        return rag.PreparedAnswer(retrieved={}, user_prompt=question)

    async def fake_stream(db_, *, chat_id, question, exclude_parent_message_id=None):
        await fake_prepare(
            db_,
            chat_id=chat_id,
            question=question,
            exclude_parent_message_id=exclude_parent_message_id,
        )
        result = _rag_result("ответ-v2")
        yield "token", result.answer
        yield "done", result

    monkeypatch.setattr(rag, "prepare_answer", fake_prepare)
    monkeypatch.setattr(chats, "stream_answer_events", fake_stream)

    response = await chats.regenerate_message(chat.id, first.id, db=db, user=user)
    events = await _consume(response)

    assert events[-1][0] == "done"
    assert db.commit_attempts == 2
    assert db.rollbacks == 1
    assistants = [o for o in db.added if isinstance(o, Message) and o.role == MessageRole.assistant]
    assert assistants[-1].variant_index == 1


@pytest.mark.asyncio
async def test_regenerate_does_not_retry_non_variant_integrity_error(monkeypatch) -> None:
    from sqlalchemy.exc import IntegrityError

    user = _user()
    chat = _chat(user.id)
    parent = _message(chat.id, content="вопрос", index=0)
    first = _message(
        chat.id, role=MessageRole.assistant, content="ответ-v1", parent_id=parent.id, index=1
    )
    db = _FakeDb([parent, first], [chat])
    monkeypatch.setattr(settings, "llm_api_key", "test-key")

    async def fake_prepare(db_, *, chat_id, question, exclude_parent_message_id=None):
        return rag.PreparedAnswer(retrieved={}, user_prompt=question)

    async def fake_stream(db_, *, chat_id, question, exclude_parent_message_id=None):
        await fake_prepare(
            db_,
            chat_id=chat_id,
            question=question,
            exclude_parent_message_id=exclude_parent_message_id,
        )
        result = _rag_result("ответ-v2")
        yield "token", result.answer
        yield "done", result

    monkeypatch.setattr(rag, "prepare_answer", fake_prepare)
    monkeypatch.setattr(chats, "stream_answer_events", fake_stream)

    response = await chats.regenerate_message(chat.id, first.id, db=db, user=user)
    orig = _ConstraintError("duplicate")
    orig.constraint_name = "citations_chunk_id_fkey"
    db.commit_error = IntegrityError("INSERT INTO messages", {}, orig)
    events = await _consume(response)

    assert events[-1] == (
        "error",
        {"detail": "Could not save assistant message", "user_message_id": str(parent.id)},
    )
    assert db.commit_attempts == 1
    assert db.rollbacks == 1
    assert not [o for o in db.added if isinstance(o, Message) and o.role == MessageRole.assistant]


@pytest.mark.asyncio
async def test_load_history_excludes_variants_only_when_parent_given() -> None:
    chat = _chat(uuid.uuid4())
    parent = _message(chat.id, content="вопрос", index=0)
    v0 = _message(
        chat.id,
        role=MessageRole.assistant,
        content="ответ-v1",
        parent_id=parent.id,
        variant=0,
        index=1,
    )
    v1 = _message(
        chat.id,
        role=MessageRole.assistant,
        content="ответ-v2",
        parent_id=parent.id,
        variant=1,
        index=2,
    )
    other_question = _message(chat.id, content="другой вопрос", index=3)
    other_answer = _message(
        chat.id,
        role=MessageRole.assistant,
        content="ответ на другой",
        parent_id=other_question.id,
        index=4,
    )
    db = StatementSession({Message: [parent, v0, v1, other_question, other_answer]})

    normal = await rag._load_history(db, chat_id=chat.id, limit=10)
    assert [m.content for m in normal] == [
        "вопрос",
        "ответ-v2",
        "другой вопрос",
        "ответ на другой",
    ]

    regen = await rag._load_history(
        db, chat_id=chat.id, limit=10, exclude_parent_message_id=parent.id
    )
    contents = [m.content for m in regen]
    assert "ответ-v1" not in contents
    assert "ответ-v2" not in contents
    assert "ответ на другой" in contents
    assert "вопрос" in contents

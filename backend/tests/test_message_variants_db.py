import asyncio
import json
import os
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio
from app.api.v1 import chats
from app.core.config import settings
from app.models import Chat, Message, User
from app.models.enums import MessageRole, UserRole
from app.schemas.message import MessageTelemetry, RagCitation, RagResult
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tests.conftest import truncate_tables

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL is not set")


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(TEST_DATABASE_URL)

    async with engine.connect() as conn:
        migrated = (await conn.execute(text("SELECT to_regclass('public.messages')"))).scalar()
    if migrated is None:
        await engine.dispose()
        pytest.skip("TEST_DATABASE_URL is not migrated; run alembic upgrade head")

    await truncate_tables(engine)
    try:
        yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        await truncate_tables(engine)
        await engine.dispose()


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


def _patch_stream(monkeypatch) -> None:
    async def fake_stream(db_, *, chat_id, question, exclude_parent_message_id=None):
        result = RagResult(
            answer="новый ответ",
            citations=[
                RagCitation(
                    chunk_id=uuid.uuid4(),
                    document_id=uuid.uuid4(),
                    source_text="фрагмент",
                    relevance_score=0.5,
                    page_number=1,
                )
            ],
            telemetry=MessageTelemetry(model_name="gpt-test"),
        )
        yield "token", result.answer
        for citation in result.citations:
            yield "citation", citation
        yield "done", result

    monkeypatch.setattr(chats, "stream_answer_events", fake_stream)


@pytest.mark.asyncio
async def test_two_regenerations_save_distinct_variants(session_factory, monkeypatch) -> None:
    _patch_stream(monkeypatch)
    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    async with session_factory() as session:
        user = User(
            id=uuid.uuid4(),
            email="variants@example.com",
            first_name="Var",
            last_name="Test",
            hashed_password="x",
            role=UserRole.user,
        )
        chat = Chat(id=uuid.uuid4(), user_id=user.id, title="chat")
        session.add_all([user, chat])
        await session.flush()
        parent = Message(chat_id=chat.id, role=MessageRole.user, content="вопрос")
        session.add(parent)
        await session.flush()
        first = Message(
            chat_id=chat.id,
            role=MessageRole.assistant,
            content="ответ-0",
            parent_message_id=parent.id,
            variant_index=0,
        )
        session.add(first)
        await session.commit()
        chat_id, user_id, parent_id, first_id = chat.id, user.id, parent.id, first.id

    actor = SimpleNamespace(id=user_id, role=UserRole.user)
    release = asyncio.Event()
    first_stream_started = asyncio.Event()

    async def fake_stream(db_, *, chat_id, question, exclude_parent_message_id=None):
        first_stream_started.set()
        await release.wait()
        result = RagResult(
            answer="новый ответ",
            citations=[],
            telemetry=MessageTelemetry(model_name="gpt-test"),
        )
        yield "token", result.answer
        yield "done", result

    monkeypatch.setattr(chats, "stream_answer_events", fake_stream)

    async def regenerate():
        async with session_factory() as session:
            response = await chats.regenerate_message(chat_id, first_id, db=session, user=actor)
            return await _consume(response)

    # Both requests allocate the next variant while the first answer is still
    # streaming, so one of them hits uq_messages_parent_variant and retries.
    task1 = asyncio.create_task(regenerate())
    task2 = asyncio.create_task(regenerate())
    await first_stream_started.wait()
    await asyncio.sleep(0.2)
    release.set()
    responses = await asyncio.gather(task1, task2)
    assert all(events[-1][0] == "done" for events in responses)

    async with session_factory() as session:
        rows = (
            await session.execute(
                Message.__table__.select().where(Message.parent_message_id == parent_id)
            )
        ).all()
        variants = sorted(row.variant_index for row in rows)
        assert variants == [0, 1, 2]
        assert all(row.content for row in rows)

    assert responses[0][-1][1]["langfuse_trace_id"] is None

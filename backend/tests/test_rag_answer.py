import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.core.config import settings
from app.models.chat import Message
from app.models.chunk import DocumentChunk
from app.models.enums import MessageRole
from app.services import rag

from tests.conftest import StatementSession

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _message(chat_id, index, *, role=MessageRole.user, content=None) -> Message:
    return Message(
        id=uuid.uuid4(),
        chat_id=chat_id,
        role=role,
        content=content if content is not None else f"msg-{index}",
        variant_index=0,
        created_at=BASE + timedelta(minutes=index),
        citations=[],
    )


def _hit(payload, score=0.8):
    return SimpleNamespace(payload=payload, score=score)


@pytest.fixture
def captured(monkeypatch):
    state = {"events": [], "prompt": None, "system": None, "embed_inputs": []}

    async def fake_embed(texts):
        state["events"].append("embed")
        state["embed_inputs"].append(list(texts))
        return [[0.1] * 3 for _ in texts]

    monkeypatch.setattr(rag, "embed_texts", fake_embed)
    return state


@pytest.mark.asyncio
async def test_prepare_answer_history_last_n_chronological_no_duplicate(
    monkeypatch, captured
) -> None:
    # Last N messages, chronological, current question not duplicated, and the
    # DB session is committed (released) before the slow embedding/search work.
    chat_id = uuid.uuid4()
    limit = settings.chat_history_limit
    history = [_message(chat_id, i) for i in range(limit + 3)]
    # the just-saved user message repeats the current question
    history.append(_message(chat_id, limit + 3, content="current question"))
    db = StatementSession({Message: history})

    original_commit = db.commit

    async def commit_spy():
        captured["events"].append("commit")
        await original_commit()

    db.commit = commit_spy

    search_calls: list[tuple] = []

    async def fake_search(query_text, embedding, *, limit):
        captured["events"].append("search")
        search_calls.append((query_text, embedding, limit))
        return []

    monkeypatch.setattr(rag.qdrant_store, "search_similar", fake_search)

    prepared = await rag.prepare_answer(db, chat_id=chat_id, question="current question")

    prompt = prepared.user_prompt
    assert captured["events"].index("commit") < captured["events"].index("embed")
    assert captured["embed_inputs"] == [["current question"]]
    assert search_calls == [("current question", [0.1, 0.1, 0.1], settings.rag_top_k)]
    # oldest messages beyond the limit are absent; newest kept, in order
    assert "msg-0" not in prompt and "msg-3" not in prompt
    last_kept = f"msg-{limit + 2}"
    assert last_kept in prompt
    assert prompt.index("msg-4") < prompt.index(last_kept)
    # current question appears once (in the question section, not duplicated
    # from history)
    assert prompt.count("current question") == 1
    assert db.commits == 1


@pytest.mark.asyncio
async def test_prepare_answer_skips_orphaned_qdrant_hits(monkeypatch, captured) -> None:
    # Hits missing chunk_id/document_id/content are skipped; orphaned vectors
    # whose chunk row is gone from Postgres are skipped too; with no usable
    # hits the prompt carries the honest empty-context marker.
    chat_id = uuid.uuid4()
    db = StatementSession({Message: [], DocumentChunk: []})

    async def fake_search(query_text, embedding, *, limit):
        return [
            _hit({"document_id": str(uuid.uuid4()), "content": "no chunk id"}),
            _hit({"chunk_id": str(uuid.uuid4()), "content": "no document"}),
            _hit({"chunk_id": str(uuid.uuid4()), "document_id": str(uuid.uuid4()), "content": ""}),
            _hit(None),
            # orphaned Qdrant vector: chunk row is gone from Postgres
            _hit(
                {
                    "chunk_id": str(uuid.uuid4()),
                    "document_id": str(uuid.uuid4()),
                    "content": "stale",
                }
            ),
        ]

    monkeypatch.setattr(rag.qdrant_store, "search_similar", fake_search)

    prepared = await rag.prepare_answer(db, chat_id=chat_id, question="q")

    assert prepared.retrieved == {}
    assert "(релевантные фрагменты не найдены)" in prepared.user_prompt


@pytest.mark.asyncio
async def test_prepare_answer_keeps_retrieved_location_fields(monkeypatch, captured) -> None:
    chat_id = uuid.uuid4()
    chunk_id = uuid.uuid4()
    document_id = uuid.uuid4()
    db = StatementSession({Message: [], DocumentChunk: [SimpleNamespace(id=chunk_id)]})

    async def fake_search(query_text, embedding, *, limit):
        return [
            _hit(
                {
                    "chunk_id": str(chunk_id),
                    "document_id": str(document_id),
                    "content": "retrieved content here",
                    "page_number": 7,
                    "section_title": "Статья 1",
                    "section_number": "1",
                    "char_start": 10,
                    "char_end": 20,
                },
                score=0.42,
            )
        ]

    monkeypatch.setattr(rag.qdrant_store, "search_similar", fake_search)

    prepared = await rag.prepare_answer(db, chat_id=chat_id, question="q")

    assert prepared.retrieved == {
        chunk_id: {
            "document_id": document_id,
            "content": "retrieved content here",
            "score": 0.42,
            "page_number": 7,
            "section_title": "Статья 1",
            "section_number": "1",
            "char_start": 10,
            "char_end": 20,
        }
    }


@pytest.mark.asyncio
async def test_telemetry_falls_back_to_configured_model_and_passes_cost(
    monkeypatch, captured
) -> None:
    chat_id = uuid.uuid4()
    db = StatementSession({Message: [], DocumentChunk: []})

    async def fake_search(query_text, embedding, *, limit):
        return []

    monkeypatch.setattr(rag.qdrant_store, "search_similar", fake_search)
    prepared = await rag.prepare_answer(db, chat_id=chat_id, question="q")

    telemetry = rag._telemetry(
        prepared=prepared,
        usage={"prompt_tokens": 5, "completion_tokens": 3},
        model_name=None,
        cost=Decimal("0.000214"),
        cost_currency="USD",
    )

    assert telemetry.model_name == settings.llm_model
    assert telemetry.prompt_tokens == 5
    assert telemetry.completion_tokens == 3
    assert telemetry.cost == Decimal("0.000214")
    assert telemetry.cost_currency == "USD"

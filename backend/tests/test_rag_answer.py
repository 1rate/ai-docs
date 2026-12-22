import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.core.config import settings
from app.models.chat import Message
from app.models.chunk import DocumentChunk
from app.models.enums import MessageRole
from app.schemas.message import LegalAnswer, LegalCitation
from app.services import rag
from app.services.llm import LlmCompletion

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


def _patch_llm(
    monkeypatch,
    state,
    answer: LegalAnswer,
    *,
    model_name="gpt-test",
    cost=None,
    cost_currency=None,
):
    async def fake_complete(*, system_prompt, user_prompt):
        state["prompt"] = user_prompt
        state["system"] = system_prompt
        return LlmCompletion(
            answer=answer,
            raw_request={"req": 1},
            raw_response={"resp": 2},
            usage={"prompt_tokens": 5, "completion_tokens": 3},
            model_name=model_name,
            cost=cost,
            cost_currency=cost_currency,
        )

    monkeypatch.setattr(rag, "complete_legal_answer", fake_complete)


@pytest.mark.asyncio
async def test_answer_question_history_last_n_chronological_no_duplicate(
    monkeypatch, captured
) -> None:
    # C7: last N messages, chronological, current question not duplicated,
    # and the DB session is committed (released) before embedding/LLM calls.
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
    _patch_llm(monkeypatch, captured, LegalAnswer(answer="ok", citations=[]))

    result = await rag.answer_question(db, chat_id=chat_id, question="current question")

    prompt = captured["prompt"]
    # commit happens before the slow embedding/LLM work (audit #6)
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
    assert result.answer == "ok"


@pytest.mark.asyncio
async def test_answer_question_skips_broken_hits_and_empty_context_marker(
    monkeypatch, captured
) -> None:
    # C8: hits missing chunk_id/document_id/content are skipped; with no
    # usable hits the prompt carries the honest empty-context marker.
    chat_id = uuid.uuid4()
    db = StatementSession({Message: []})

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
    # LLM hallucinates a citation to a chunk that was never retrieved: the
    # production filter must drop it (review finding).
    _patch_llm(
        monkeypatch,
        captured,
        LegalAnswer(
            answer="не знаю",
            citations=[LegalCitation(chunk_id=uuid.uuid4(), source_text="hallucinated")],
        ),
    )

    result = await rag.answer_question(db, chat_id=chat_id, question="q")

    assert "(релевантные фрагменты не найдены)" in captured["prompt"]
    assert result.citations == []


@pytest.mark.asyncio
async def test_answer_question_citation_fallbacks_come_from_retrieved(
    monkeypatch, captured
) -> None:
    # C9: LLM citation without source_text/score falls back to the retrieved
    # content/score; document_id always comes from retrieved, never the LLM.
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
    _patch_llm(
        monkeypatch,
        captured,
        LegalAnswer(
            answer="ответ",
            citations=[
                LegalCitation(chunk_id=chunk_id, source_text="  ", relevance_score=None),
                # duplicate citation to the same chunk must be deduped
                LegalCitation(chunk_id=chunk_id, source_text="dup", relevance_score=0.1),
            ],
        ),
    )

    result = await rag.answer_question(db, chat_id=chat_id, question="q")

    (citation,) = result.citations
    assert citation.chunk_id == chunk_id
    assert citation.document_id == document_id
    assert citation.source_text == "retrieved content here"
    assert citation.relevance_score == 0.42
    assert citation.page_number == 7
    assert citation.section_number == "1"
    assert citation.section_title == "Статья 1"
    assert citation.char_start == 10
    assert citation.char_end == 20
    # telemetry/raw pass through from the LLM call
    assert result.telemetry.prompt_tokens == 5
    assert result.raw_response == {"resp": 2}


@pytest.mark.asyncio
async def test_answer_question_telemetry_uses_completion_model_and_cost(
    monkeypatch, captured
) -> None:
    chat_id = uuid.uuid4()
    db = StatementSession({Message: []})

    async def fake_search(query_text, embedding, *, limit):
        return []

    monkeypatch.setattr(rag.qdrant_store, "search_similar", fake_search)
    _patch_llm(
        monkeypatch,
        captured,
        LegalAnswer(answer="ok", citations=[]),
        model_name="actual-deployment-model",
        cost=Decimal("0.000214"),
        cost_currency="USD",
    )

    result = await rag.answer_question(db, chat_id=chat_id, question="q")

    assert result.telemetry.model_name == "actual-deployment-model"
    assert result.telemetry.cost == Decimal("0.000214")
    assert result.telemetry.cost_currency == "USD"


@pytest.mark.asyncio
async def test_answer_question_telemetry_falls_back_to_configured_model(
    monkeypatch, captured
) -> None:
    chat_id = uuid.uuid4()
    db = StatementSession({Message: []})

    async def fake_search(query_text, embedding, *, limit):
        return []

    monkeypatch.setattr(rag.qdrant_store, "search_similar", fake_search)
    _patch_llm(
        monkeypatch,
        captured,
        LegalAnswer(answer="ok", citations=[]),
        model_name=None,
        cost=None,
        cost_currency=None,
    )

    result = await rag.answer_question(db, chat_id=chat_id, question="q")

    assert result.telemetry.model_name == settings.llm_model
    assert result.telemetry.cost is None
    assert result.telemetry.cost_currency is None

import time
import uuid
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import tracing
from app.core.config import settings
from app.models.chat import Message
from app.models.enums import MessageRole
from app.schemas.message import LegalCitation, MessageTelemetry, RagCitation, RagResult
from app.services import qdrant_store
from app.services.embeddings import embed_texts
from app.services.llm import complete_legal_answer

SYSTEM_PROMPT = """\
Ты юридический ассистент. Отвечай только на основе переданного контекста \
из документов.
Если в контексте нет ответа — честно скажи, что в загруженных документах \
этого нет.
Не выдумывай нормы, статьи и факты вне контекста.

Верни строго JSON:
{
  "answer": "текст ответа",
  "citations": [
    {
      "chunk_id": "uuid чанка из контекста",
      "source_text": "краткая цитата из чанка",
      "relevance_score": 0.0
    }
  ]
}
В citations используй только chunk_id из контекста.
Если цитировать нечего — верни пустой массив citations.
"""


async def _load_history(
    db: AsyncSession,
    *,
    chat_id: uuid.UUID,
    limit: int,
) -> list[Message]:
    result = await db.execute(
        select(Message)
        .where(Message.chat_id == chat_id)
        .order_by(Message.created_at.desc())
        .limit(limit)
    )
    messages = list(result.scalars().all())
    messages.reverse()
    return messages


def _format_history(messages: list[Message]) -> str:
    if not messages:
        return "(история пуста)"
    lines: list[str] = []
    for message in messages:
        lines.append(f"{message.role.value}: {message.content}")
    return "\n".join(lines)


def _payload_int(payload: dict[str, Any], key: str) -> Optional[int]:
    value = payload.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _location_fields(meta: dict[str, Any]) -> dict[str, Any]:
    return {
        "page_number": meta.get("page_number"),
        "section_title": meta.get("section_title"),
        "section_number": meta.get("section_number"),
        "char_start": meta.get("char_start"),
        "char_end": meta.get("char_end"),
    }


def _to_rag_citations(
    legal_citations: list[LegalCitation],
    retrieved: dict[uuid.UUID, dict],
) -> list[RagCitation]:
    citations: list[RagCitation] = []
    seen: set[uuid.UUID] = set()
    for item in legal_citations:
        if item.chunk_id not in retrieved or item.chunk_id in seen:
            continue
        seen.add(item.chunk_id)
        meta = retrieved[item.chunk_id]
        source_text = (item.source_text or "").strip() or meta["content"][:400]
        citations.append(
            RagCitation(
                chunk_id=item.chunk_id,
                document_id=meta["document_id"],
                source_text=source_text,
                relevance_score=item.relevance_score
                if item.relevance_score is not None
                else meta["score"],
                **_location_fields(meta),
            )
        )

    return citations


async def answer_question(
    db: AsyncSession,
    *,
    chat_id: uuid.UUID,
    question: str,
) -> RagResult:
    if not tracing.langfuse_enabled():
        return await _answer_question_inner(db, chat_id=chat_id, question=question)
    with tracing.get_langfuse().start_as_current_span(
        name="rag-answer", input={"question": question}
    ) as span:
        result = await _answer_question_inner(db, chat_id=chat_id, question=question)
        span.update(
            output={
                "answer": result.answer,
                "chunk_ids": [str(c.chunk_id) for c in result.citations],
            }
        )
        result.langfuse_trace_id = tracing.current_trace_id()
        return result


async def _answer_question_inner(
    db: AsyncSession,
    *,
    chat_id: uuid.UUID,
    question: str,
) -> RagResult:
    started = time.perf_counter()

    history = await _load_history(
        db,
        chat_id=chat_id,
        limit=settings.chat_history_limit,
    )
    if history and history[-1].role == MessageRole.user and history[-1].content == question:
        history = history[:-1]

    # Release the read transaction before the slow embedding/LLM calls;
    # expire_on_commit=False keeps the loaded history objects usable.
    await db.commit()

    query_embedding = (await embed_texts([question]))[0]
    hits = await qdrant_store.search_similar(
        question,
        query_embedding,
        limit=settings.rag_top_k,
    )

    retrieved: dict[uuid.UUID, dict] = {}
    context_blocks: list[str] = []
    for hit in hits:
        payload = hit.payload or {}
        chunk_raw = payload.get("chunk_id")
        document_raw = payload.get("document_id")
        content = payload.get("content") or ""
        if not chunk_raw or not document_raw or not content:
            continue
        chunk_id = uuid.UUID(str(chunk_raw))
        document_id = uuid.UUID(str(document_raw))
        score = float(hit.score) if hit.score is not None else None
        # Location is answer-time only (from the Qdrant payload): persisted
        # Citation rows keep just the source_text snapshot, so history has no
        # page/section until citation history joins them back from the chunk
        # row by chunk_id to deep-link into the original file.
        meta: dict[str, Any] = {
            "document_id": document_id,
            "content": content,
            "score": score,
            "page_number": _payload_int(payload, "page_number"),
            "section_title": payload.get("section_title"),
            "section_number": payload.get("section_number"),
            "char_start": _payload_int(payload, "char_start"),
            "char_end": _payload_int(payload, "char_end"),
        }
        retrieved[chunk_id] = meta
        location = ""
        if meta["page_number"] is not None:
            location += f" page={meta['page_number']}"
        if meta["section_title"]:
            location += f" section={meta['section_title']}"
        context_blocks.append(
            f"[chunk_id={chunk_id} document_id={document_id} score={score}{location}]\n{content}"
        )

    context_text = (
        "\n\n---\n\n".join(context_blocks)
        if context_blocks
        else "(релевантные фрагменты не найдены)"
    )
    user_prompt = (
        f"История диалога:\n{_format_history(history)}\n\n"
        f"Контекст из документов:\n{context_text}\n\n"
        f"Вопрос пользователя:\n{question}"
    )

    completion = await complete_legal_answer(
        system_prompt=SYSTEM_PROMPT,
        user_prompt=user_prompt,
    )

    citations = _to_rag_citations(completion.answer.citations, retrieved)
    latency_ms = int((time.perf_counter() - started) * 1000)
    usage = completion.usage
    prompt_tokens = usage.get("prompt_tokens") if usage else None
    completion_tokens = usage.get("completion_tokens") if usage else None

    return RagResult(
        answer=completion.answer.answer.strip(),
        citations=citations,
        telemetry=MessageTelemetry(
            model_name=completion.model_name or settings.llm_model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=latency_ms,
            cost=completion.cost,
            cost_currency=completion.cost_currency,
        ),
        raw_request=completion.raw_request,
        raw_response=completion.raw_response,
    )

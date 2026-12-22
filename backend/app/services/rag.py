import json
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Optional

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import tracing
from app.core.config import settings
from app.models.chat import Message
from app.models.chunk import DocumentChunk
from app.models.enums import MessageRole
from app.schemas.message import (
    LegalAnswer,
    LegalCitation,
    MessageTelemetry,
    RagCitation,
    RagResult,
)
from app.services import qdrant_store
from app.services.embeddings import embed_texts
from app.services.llm import (
    LlmCompletionError,
    StreamDone,
    complete_legal_answer,
    stream_legal_answer,
)
from app.services.stream_json import AnswerDeltaExtractor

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
    exclude_parent_message_id: Optional[uuid.UUID] = None,
) -> list[Message]:
    if limit <= 0:
        return []
    # Regenerated assistant rows share a parent. Walk newest-first in bounded
    # pages and keep the first row per parent, so old variants cannot crowd out
    # real history or appear as extra dialogue turns.
    batch_size = max(limit * 4, 50)
    offset = 0
    chosen: list[Message] = []
    seen_parents: set[tuple[str, uuid.UUID]] = set()
    while len(chosen) < limit:
        query = (
            select(Message)
            .where(Message.chat_id == chat_id)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .offset(offset)
            .limit(batch_size)
        )
        if exclude_parent_message_id is not None:
            # parent_message_id != NULL drops every assistant row, so only filter when asked.
            query = query.where(
                or_(
                    Message.parent_message_id.is_(None),
                    Message.parent_message_id != exclude_parent_message_id,
                )
            )
        result = await db.execute(query)
        batch = list(result.scalars().all())
        for message in batch:
            # Assistant rows share their parent's id; the parent row itself is
            # a separate message, so its key must be in a different namespace.
            parent_key = (
                ("parent", message.parent_message_id)
                if message.parent_message_id is not None
                else ("message", message.id)
            )
            if parent_key in seen_parents:
                continue
            seen_parents.add(parent_key)
            chosen.append(message)
            if len(chosen) == limit:
                break
        if len(batch) < batch_size:
            break
        offset += len(batch)
    chosen.reverse()
    return chosen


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


@dataclass
class PreparedAnswer:
    retrieved: dict[uuid.UUID, dict]
    user_prompt: str
    started: float = field(default_factory=time.perf_counter)


async def prepare_answer(
    db: AsyncSession,
    *,
    chat_id: uuid.UUID,
    question: str,
    exclude_parent_message_id: Optional[uuid.UUID] = None,
) -> PreparedAnswer:
    started = time.perf_counter()
    history = await _load_history(
        db,
        chat_id=chat_id,
        limit=settings.chat_history_limit,
        exclude_parent_message_id=exclude_parent_message_id,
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

    parsed_hits: list[tuple[Any, uuid.UUID, uuid.UUID, str, dict[str, Any]]] = []
    for hit in hits:
        payload = hit.payload or {}
        chunk_raw = payload.get("chunk_id")
        document_raw = payload.get("document_id")
        content = payload.get("content") or ""
        if not chunk_raw or not document_raw or not content:
            continue
        parsed_hits.append(
            (hit, uuid.UUID(str(chunk_raw)), uuid.UUID(str(document_raw)), content, payload)
        )

    # Deleted documents can leave orphaned vectors when Qdrant cleanup failed;
    # only chunks that still exist in Postgres may enter the prompt or citations.
    existing_chunk_ids: set[uuid.UUID] = set()
    if parsed_hits:
        result = await db.execute(
            select(DocumentChunk.id).where(
                DocumentChunk.id.in_([chunk_id for _, chunk_id, *_ in parsed_hits])
            )
        )
        existing_chunk_ids = set(result.scalars().all())
        await db.commit()

    retrieved: dict[uuid.UUID, dict] = {}
    context_blocks: list[str] = []
    for hit, chunk_id, document_id, content, payload in parsed_hits:
        if chunk_id not in existing_chunk_ids:
            continue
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
    return PreparedAnswer(
        retrieved=retrieved,
        user_prompt=user_prompt,
        started=started,
    )


def finalize_citations(legal_answer: LegalAnswer, prepared: PreparedAnswer) -> list[RagCitation]:
    return _to_rag_citations(legal_answer.citations, prepared.retrieved)


def _telemetry(
    *,
    prepared: PreparedAnswer,
    usage: Optional[dict[str, Any]],
    model_name: Optional[str],
    cost: Any,
    cost_currency: Optional[str],
) -> MessageTelemetry:
    prompt_tokens = usage.get("prompt_tokens") if usage else None
    completion_tokens = usage.get("completion_tokens") if usage else None
    return MessageTelemetry(
        model_name=model_name or settings.llm_model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        latency_ms=int((time.perf_counter() - prepared.started) * 1000),
        cost=cost,
        cost_currency=cost_currency,
    )


def _update_span(span, result: RagResult) -> None:
    span.update(
        output={
            "answer": result.answer,
            "chunk_ids": [str(c.chunk_id) for c in result.citations],
        }
    )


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
        _update_span(span, result)
        result.langfuse_trace_id = tracing.current_trace_id()
        return result


async def _answer_question_inner(
    db: AsyncSession,
    *,
    chat_id: uuid.UUID,
    question: str,
) -> RagResult:
    prepared = await prepare_answer(db, chat_id=chat_id, question=question)

    completion = await complete_legal_answer(
        system_prompt=SYSTEM_PROMPT,
        user_prompt=prepared.user_prompt,
    )
    citations = finalize_citations(completion.answer, prepared)
    return RagResult(
        answer=completion.answer.answer.strip(),
        citations=citations,
        telemetry=_telemetry(
            prepared=prepared,
            usage=completion.usage,
            model_name=completion.model_name,
            cost=completion.cost,
            cost_currency=completion.cost_currency,
        ),
        raw_request=completion.raw_request,
        raw_response=completion.raw_response,
    )


async def stream_answer_events(
    db: AsyncSession,
    *,
    chat_id: uuid.UUID,
    question: str,
    exclude_parent_message_id: Optional[uuid.UUID] = None,
) -> AsyncIterator[tuple[str, Any]]:
    """Yield ("token", str), then ("citation", RagCitation), then ("done", RagResult)."""
    if not tracing.langfuse_enabled():
        async for event in _stream_answer_inner(
            db,
            chat_id=chat_id,
            question=question,
            exclude_parent_message_id=exclude_parent_message_id,
        ):
            yield event
        return
    with tracing.get_langfuse().start_as_current_span(
        name="rag-answer", input={"question": question}
    ) as span:
        async for event in _stream_answer_inner(
            db,
            chat_id=chat_id,
            question=question,
            exclude_parent_message_id=exclude_parent_message_id,
        ):
            if event[0] == "done":
                _update_span(span, event[1])
                event[1].langfuse_trace_id = tracing.current_trace_id()
            yield event


async def _stream_answer_inner(
    db: AsyncSession,
    *,
    chat_id: uuid.UUID,
    question: str,
    exclude_parent_message_id: Optional[uuid.UUID] = None,
) -> AsyncIterator[tuple[str, Any]]:
    prepared = await prepare_answer(
        db,
        chat_id=chat_id,
        question=question,
        exclude_parent_message_id=exclude_parent_message_id,
    )

    extractor = AnswerDeltaExtractor()
    done: Optional[StreamDone] = None
    async for item in stream_legal_answer(
        system_prompt=SYSTEM_PROMPT,
        user_prompt=prepared.user_prompt,
    ):
        if isinstance(item, StreamDone):
            done = item
            continue
        for delta in extractor.feed(item.content):
            yield "token", delta

    assert done is not None, "stream_legal_answer ended without StreamDone"
    raw_content = extractor.raw_text
    try:
        legal_answer = LegalAnswer.model_validate_json(raw_content)
    except Exception:
        try:
            legal_answer = LegalAnswer.model_validate(json.loads(raw_content))
        except Exception as exc:
            raise LlmCompletionError("LLM returned invalid LegalAnswer JSON") from exc

    citations = finalize_citations(legal_answer, prepared)
    for citation in citations:
        yield "citation", citation

    result = RagResult(
        answer=legal_answer.answer.strip(),
        citations=citations,
        telemetry=_telemetry(
            prepared=prepared,
            usage=done.usage,
            model_name=done.model_name,
            cost=done.cost,
            cost_currency=done.cost_currency,
        ),
        raw_request=done.raw_request,
        raw_response={"content": raw_content},
    )
    yield "done", result

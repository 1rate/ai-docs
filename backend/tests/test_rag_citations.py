import uuid

from app.schemas.message import LegalCitation
from app.services.rag import _to_rag_citations


def _retrieved(chunk_id: uuid.UUID, document_id: uuid.UUID, content: str = "chunk") -> dict:
    return {"document_id": document_id, "content": content, "score": 0.5}


def test_to_rag_citations_keeps_only_retrieved_ids_and_dedupes() -> None:
    document_id = uuid.uuid4()
    kept = uuid.uuid4()
    not_retrieved = uuid.uuid4()
    retrieved = {kept: _retrieved(kept, document_id)}

    citations = _to_rag_citations(
        [
            LegalCitation(chunk_id=kept, source_text="quote"),
            LegalCitation(chunk_id=kept, source_text="same chunk again"),
            LegalCitation(chunk_id=not_retrieved, source_text="fabricated chunk"),
        ],
        retrieved,
    )

    assert [citation.chunk_id for citation in citations] == [kept]
    assert citations[0].document_id == document_id
    assert citations[0].source_text == "quote"


def test_to_rag_citations_returns_empty_when_model_cited_nothing() -> None:
    retrieved = {uuid.uuid4(): _retrieved(uuid.uuid4(), uuid.uuid4())}

    assert _to_rag_citations([], retrieved) == []

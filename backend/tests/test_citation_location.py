import uuid
from datetime import datetime, timezone

from app.models.chunk import DocumentChunk
from app.models.citation import Citation
from app.schemas.message import CitationRead

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _citation(chunk, *, chunk_id=None) -> Citation:
    return Citation(
        id=uuid.uuid4(),
        message_id=uuid.uuid4(),
        chunk_id=chunk_id if chunk_id is not None else (chunk.id if chunk is not None else None),
        document_id=uuid.uuid4(),
        source_text="цитата",
        relevance_score=0.5,
        position=0,
        created_at=BASE,
        chunk=chunk,
    )


def test_citation_read_exposes_chunk_location() -> None:
    chunk = DocumentChunk(
        id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        chunk_index=0,
        content="текст",
        content_hash="0" * 64,
        qdrant_point_id=uuid.uuid4(),
        embedding_model="test",
        page_number=2,
        section_number="12",
        section_title="Оплата труда",
    )

    payload = CitationRead.model_validate(_citation(chunk))

    assert payload.page_number == 2
    assert payload.section_number == "12"
    assert payload.section_title == "Оплата труда"


def test_citation_read_without_chunk_has_no_location() -> None:
    # ON DELETE SET NULL leaves chunk_id NULL and chunk None.
    payload = CitationRead.model_validate(_citation(None))

    assert payload.page_number is None
    assert payload.section_number is None
    assert payload.section_title is None

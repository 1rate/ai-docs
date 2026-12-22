import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import REAL, DateTime, ForeignKey, Index, Integer, Text, func, inspect
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class Citation(Base):
    __tablename__ = "citations"
    __table_args__ = (
        Index("idx_citations_message", "message_id"),
        Index("idx_citations_chunk", "chunk_id"),
        Index("idx_citations_document", "document_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    message_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("messages.id", ondelete="CASCADE"),
        nullable=False,
    )
    chunk_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("document_chunks.id", ondelete="SET NULL"),
        nullable=True,
    )
    document_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="SET NULL"),
        nullable=True,
    )
    source_text: Mapped[str] = mapped_column(Text, nullable=False)
    relevance_score: Mapped[Optional[float]] = mapped_column(REAL, nullable=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    message = relationship("Message", back_populates="citations")
    chunk = relationship("DocumentChunk", back_populates="citations")
    document = relationship("Document", back_populates="citations")

    # Location lives on the chunk; None instead of a lazy load when the chunk
    # is gone or was not eager-loaded (a lazy load in async context raises).
    @property
    def page_number(self) -> Optional[int]:
        return _chunk_field(self, "page_number")

    @property
    def section_number(self) -> Optional[str]:
        return _chunk_field(self, "section_number")

    @property
    def section_title(self) -> Optional[str]:
        return _chunk_field(self, "section_title")


def _chunk_field(citation: Citation, field: str) -> Optional[object]:
    if "chunk" in inspect(citation).unloaded:
        return None
    chunk = citation.chunk
    return getattr(chunk, field) if chunk is not None else None

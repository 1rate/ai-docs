import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


# Writer-only заготовка for atomic index rebuilds: indexing maintains exactly
# one is_current row per document so search can always tell which vector copy
# is live, and stale copies (embedding model changed) can be found and rebuilt.
# No reader yet. Deleting the table was considered and rejected — retrofitting
# the pointer later would lose which index was current when.
class DocumentIndexStatus(Base):
    __tablename__ = "document_index_status"
    __table_args__ = (
        UniqueConstraint(
            "document_id",
            "qdrant_collection",
            name="uq_doc_index_collection",
        ),
        Index(
            "uq_doc_index_current",
            "document_id",
            unique=True,
            postgresql_where=text("is_current"),
        ),
        Index("idx_doc_index_model", "embedding_model"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    embedding_model: Mapped[str] = mapped_column(String(100), nullable=False)
    sparse_model: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    qdrant_collection: Mapped[str] = mapped_column(String(100), nullable=False)
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False)
    is_current: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    indexed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    document = relationship("Document", back_populates="index_statuses")

"""drop unused columns and document_index_status

Revision ID: b5d81f0c4a72
Revises: e9b7c4a21f08
Create Date: 2026-12-10 10:00:00.000000

"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b5d81f0c4a72"
down_revision: Union[str, None] = "e9b7c4a21f08"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_index("idx_documents_metadata", table_name="documents")
    op.drop_column("documents", "metadata")
    op.drop_column("documents", "page_count")

    op.drop_column("document_chunks", "metadata")
    op.drop_column("document_chunks", "page_number")
    op.drop_column("document_chunks", "section_title")
    op.drop_column("document_chunks", "section_number")
    op.drop_column("document_chunks", "char_start")
    op.drop_column("document_chunks", "char_end")

    op.drop_column("messages", "langfuse_trace_id")

    op.drop_table("document_index_status")


def downgrade() -> None:
    # The table was write-only, so it is restored empty; reindexing refills it.
    op.create_table(
        "document_index_status",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("document_id", sa.UUID(), nullable=False),
        sa.Column("embedding_model", sa.String(length=100), nullable=False),
        sa.Column("qdrant_collection", sa.String(length=100), nullable=False),
        sa.Column("chunk_count", sa.Integer(), nullable=False),
        sa.Column("is_current", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "indexed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("document_id", "qdrant_collection", name="uq_doc_index_collection"),
    )
    op.create_index(
        "uq_doc_index_current",
        "document_index_status",
        ["document_id"],
        unique=True,
        postgresql_where=sa.text("is_current"),
    )
    op.create_index("idx_doc_index_model", "document_index_status", ["embedding_model"])

    op.add_column("messages", sa.Column("langfuse_trace_id", sa.String(length=100), nullable=True))

    op.add_column("document_chunks", sa.Column("char_end", sa.Integer(), nullable=True))
    op.add_column("document_chunks", sa.Column("char_start", sa.Integer(), nullable=True))
    op.add_column(
        "document_chunks", sa.Column("section_number", sa.String(length=50), nullable=True)
    )
    op.add_column(
        "document_chunks", sa.Column("section_title", sa.String(length=500), nullable=True)
    )
    op.add_column("document_chunks", sa.Column("page_number", sa.Integer(), nullable=True))
    op.add_column(
        "document_chunks",
        sa.Column(
            "metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )

    op.add_column("documents", sa.Column("page_count", sa.Integer(), nullable=True))
    op.add_column(
        "documents",
        sa.Column(
            "metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.create_index(
        "idx_documents_metadata",
        "documents",
        ["metadata"],
        postgresql_using="gin",
    )

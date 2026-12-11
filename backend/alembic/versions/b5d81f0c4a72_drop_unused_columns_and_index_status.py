"""drop unused metadata columns and langfuse_trace_id

Revision ID: b5d81f0c4a72
Revises: e9b7c4a21f08
Create Date: 2026-12-10 10:00:00.000000

Only columns with no writer and no defined semantics are dropped.
Chunk location (page/section/char offsets), documents.page_count and
document_index_status stay: paged chunking needs the location columns and
atomic index rebuilds need the current-index pointer, and indexing now
actually writes all of them.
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

    op.drop_column("document_chunks", "metadata")

    op.drop_column("messages", "langfuse_trace_id")


def downgrade() -> None:
    op.add_column("messages", sa.Column("langfuse_trace_id", sa.String(length=100), nullable=True))

    op.add_column(
        "document_chunks",
        sa.Column(
            "metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )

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

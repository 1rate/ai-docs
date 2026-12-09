"""citations survive document deletion

Revision ID: e9b7c4a21f08
Revises: c1a2b3d4e5f6
Create Date: 2026-12-09 12:00:00.000000

"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = "e9b7c4a21f08"
down_revision: Union[str, None] = "c1a2b3d4e5f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column("citations", "chunk_id", existing_type=sa.UUID(), nullable=True)
    op.alter_column("citations", "document_id", existing_type=sa.UUID(), nullable=True)
    op.drop_constraint("citations_chunk_id_fkey", "citations", type_="foreignkey")
    op.drop_constraint("citations_document_id_fkey", "citations", type_="foreignkey")
    op.create_foreign_key(
        "citations_chunk_id_fkey",
        "citations",
        "document_chunks",
        ["chunk_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "citations_document_id_fkey",
        "citations",
        "documents",
        ["document_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint("citations_chunk_id_fkey", "citations", type_="foreignkey")
    op.drop_constraint("citations_document_id_fkey", "citations", type_="foreignkey")
    op.create_foreign_key(
        "citations_chunk_id_fkey",
        "citations",
        "document_chunks",
        ["chunk_id"],
        ["id"],
    )
    op.create_foreign_key(
        "citations_document_id_fkey",
        "citations",
        "documents",
        ["document_id"],
        ["id"],
    )
    # Fails if a citation outlived its document; restore such rows by hand first.
    op.alter_column("citations", "chunk_id", existing_type=sa.UUID(), nullable=False)
    op.alter_column("citations", "document_id", existing_type=sa.UUID(), nullable=False)

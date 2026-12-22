"""align schema with models

Revision ID: 9f1c2a4b7d10
Revises: 4d2e8b1c6f9a
Create Date: 2026-12-22 00:00:00
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = "9f1c2a4b7d10"
down_revision: Union[str, None] = "4d2e8b1c6f9a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_constraint("documents_uploaded_by_fkey", "documents", type_="foreignkey")
    op.alter_column("documents", "uploaded_by", existing_type=sa.UUID(), nullable=True)
    op.create_foreign_key(
        "documents_uploaded_by_fkey",
        "documents",
        "users",
        ["uploaded_by"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint("documents_uploaded_by_fkey", "documents", type_="foreignkey")
    op.create_foreign_key(
        "documents_uploaded_by_fkey",
        "documents",
        "users",
        ["uploaded_by"],
        ["id"],
        ondelete="CASCADE",
    )
    op.alter_column("documents", "uploaded_by", existing_type=sa.UUID(), nullable=False)

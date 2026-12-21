"""add sparse_model to document_index_status

Revision ID: c7f3a1e9d2b4
Revises: 8f3a2c1d4e5b
Create Date: 2026-12-21 12:00:00.000000

"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = "c7f3a1e9d2b4"
down_revision: Union[str, None] = "8f3a2c1d4e5b"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "document_index_status",
        sa.Column("sparse_model", sa.String(length=100), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("document_index_status", "sparse_model")

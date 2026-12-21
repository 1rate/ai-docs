"""add messages langfuse_trace_id

Revision ID: 8f3a2c1d4e5b
Revises: b5d81f0c4a72
Create Date: 2026-12-21 12:00:00.000000

"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = "8f3a2c1d4e5b"
down_revision: Union[str, None] = "b5d81f0c4a72"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "messages",
        sa.Column("langfuse_trace_id", sa.String(length=100), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("messages", "langfuse_trace_id")

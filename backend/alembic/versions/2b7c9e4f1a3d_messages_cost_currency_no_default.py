"""messages cost_currency no default

Revision ID: 2b7c9e4f1a3d
Revises: 8f3a2c1d4e5b
Create Date: 2026-12-21 14:00:00.000000

"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = "2b7c9e4f1a3d"
down_revision: Union[str, None] = "c7f3a1e9d2b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        "messages",
        "cost_currency",
        existing_type=sa.String(length=10),
        server_default=None,
        existing_nullable=True,
    )
    # Старый код всегда писал cost=None, cost_currency="USD": валюта без стоимости ложная.
    op.execute("UPDATE messages SET cost_currency = NULL WHERE cost IS NULL")


def downgrade() -> None:
    op.alter_column(
        "messages",
        "cost_currency",
        existing_type=sa.String(length=10),
        server_default="USD",
        existing_nullable=True,
    )

"""unique message variant per parent

Revision ID: 4d2e8b1c6f9a
Revises: 2b7c9e4f1a3d
Create Date: 2026-12-21 15:00:00.000000

"""

from collections.abc import Sequence
from typing import Union

from alembic import op

revision: str = "4d2e8b1c6f9a"
down_revision: Union[str, None] = "2b7c9e4f1a3d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_index("idx_messages_parent", table_name="messages")
    op.create_unique_constraint(
        "uq_messages_parent_variant",
        "messages",
        ["parent_message_id", "variant_index"],
    )


def downgrade() -> None:
    op.drop_constraint("uq_messages_parent_variant", "messages", type_="unique")
    op.create_index("idx_messages_parent", "messages", ["parent_message_id", "variant_index"])

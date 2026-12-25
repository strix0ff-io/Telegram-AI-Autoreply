"""Durable per-conversation generation indicator."""

import sqlalchemy as sa
from alembic import op

revision = "c512b0ec4a21"
down_revision = "b6c08d335f11"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("conversations", sa.Column("indicator_message_id", sa.BigInteger(), nullable=True))
    op.add_column(
        "conversations", sa.Column("indicator_started_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade():
    op.drop_column("conversations", "indicator_started_at")
    op.drop_column("conversations", "indicator_message_id")

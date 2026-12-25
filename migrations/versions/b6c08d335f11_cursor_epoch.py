"""Polling recovery across Telegram update ID epochs."""

import sqlalchemy as sa
from alembic import op

revision = "b6c08d335f11"
down_revision = "734edb3c29fa"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "poll_cursor",
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.alter_column("poll_cursor", "updated_at", server_default=None)


def downgrade():
    op.drop_column("poll_cursor", "updated_at")

"""Source-scoped Russian/Latin full-text retrieval."""

import sqlalchemy as sa
from alembic import op

revision = "734edb3c29fa"
down_revision = "b78ca359e33a"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index(
        "ix_messages_search",
        "messages",
        [sa.text("to_tsvector('russian'::regconfig, text)")],
        postgresql_using="gin",
    )


def downgrade():
    op.drop_index("ix_messages_search", table_name="messages")

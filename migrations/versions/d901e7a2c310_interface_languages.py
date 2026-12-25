"""Default to English while preserving custom prompts and other settings."""

from alembic import op

revision = "d901e7a2c310"
down_revision = "c512b0ec4a21"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        UPDATE owners
        SET settings = (
            settings::jsonb ||
            CASE WHEN settings::jsonb ? 'language' THEN '{}'::jsonb
                 ELSE '{"language": "en"}'::jsonb END ||
            CASE WHEN settings->>'owner_prompt' = 'Отвечай кратко и дружелюбно на языке собеседника.'
                 THEN jsonb_build_object('owner_prompt',
                     'Keep replies brief and friendly, and use the other person''s language.')
                 ELSE '{}'::jsonb END
        )::json,
        settings_revision = settings_revision + 1
        WHERE NOT (settings::jsonb ? 'language')
           OR settings->>'owner_prompt' = 'Отвечай кратко и дружелюбно на языке собеседника.'
    """)


def downgrade():
    # Prompts are user-editable data; never overwrite them when rolling back.
    op.execute("""
        UPDATE owners SET settings = (settings::jsonb - 'language')::json,
                          settings_revision = settings_revision + 1
        WHERE settings::jsonb ? 'language'
    """)

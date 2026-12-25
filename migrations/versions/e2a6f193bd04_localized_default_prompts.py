"""Track default prompts, localize them, and shorten the default manual pause."""

import sqlalchemy as sa
from alembic import op

revision = "e2a6f193bd04"
down_revision = "d901e7a2c310"
branch_labels = None
depends_on = None

# Frozen migration data: do not import mutable application defaults here.
PROMPTS = {
    "en": "Keep replies brief and friendly, and use the other person's language.",
    "zh": "请简短、友好地回复，并使用对方的语言。",
    "fr": "Réponds de façon brève et amicale, dans la langue de ton interlocuteur.",
    "es": "Responde de forma breve y amable, en el idioma de la otra persona.",
    "ru": "Отвечай кратко и дружелюбно на языке собеседника.",
}


def owners_table():
    return sa.table(
        "owners",
        sa.column("id", sa.BigInteger()),
        sa.column("settings", sa.JSON()),
        sa.column("settings_revision", sa.Integer()),
    )


def upgrade():
    connection = op.get_bind()
    owners = owners_table()
    for row in connection.execute(sa.select(owners.c.id, owners.c.settings)).mappings().all():
        settings = dict(row["settings"])
        if "owner_prompt_is_default" not in settings:
            settings["owner_prompt_is_default"] = (
                "owner_prompt" not in settings or settings["owner_prompt"] in PROMPTS.values()
            )
        if settings["owner_prompt_is_default"] is True:
            settings["owner_prompt"] = PROMPTS.get(settings.get("language", "en"), PROMPTS["en"])
        if settings.get("manual_pause_seconds", 1800) == 1800:
            settings["manual_pause_seconds"] = 180
        if settings != row["settings"]:
            connection.execute(
                owners.update()
                .where(owners.c.id == row["id"])
                .values(
                    settings=settings,
                    settings_revision=owners.c.settings_revision + 1,
                )
            )


def downgrade():
    # Preserve editable prompts and pause values. The previous version cannot
    # read the provenance field or the Russian locale.
    op.execute("""
        UPDATE owners
        SET settings = ((settings::jsonb - 'owner_prompt_is_default') ||
            CASE WHEN settings->>'language' = 'ru' THEN '{"language": "en"}'::jsonb
                 ELSE '{}'::jsonb END)::json,
            settings_revision = settings_revision + 1
        WHERE settings::jsonb ? 'owner_prompt_is_default' OR settings->>'language' = 'ru'
    """)

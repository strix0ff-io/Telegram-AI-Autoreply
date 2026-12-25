"""Built-in owner prompts, kept separate from user-authored instructions."""

DEFAULT_OWNER_PROMPTS = {
    "en": "Keep replies brief and friendly, and use the other person's language.",
    "zh": "请简短、友好地回复，并使用对方的语言。",
    "fr": "Réponds de façon brève et amicale, dans la langue de ton interlocuteur.",
    "es": "Responde de forma breve y amable, en el idioma de la otra persona.",
    "ru": "Отвечай кратко и дружелюбно на языке собеседника.",
}


def default_owner_prompt(language: str) -> str:
    if not isinstance(language, str):
        return DEFAULT_OWNER_PROMPTS["en"]
    return DEFAULT_OWNER_PROMPTS.get(language, DEFAULT_OWNER_PROMPTS["en"])

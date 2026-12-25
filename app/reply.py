import re

from app.i18n import LANGUAGES, tr

AI_SIGNATURE = tr("signature", language="en")


def strip_model_reasoning(text: str) -> str:
    """Extract Gemma's final answer; an unfinished thought block has no usable answer.

    Only parse leading channel framing, so ordinary HTML and quoted tags in an
    otherwise plain answer remain intact. Some servers consume the opening
    thought token in the prompt but still return the closing delimiter.
    """
    text = text.strip()
    while text.startswith(("<|channel>", "<channel|>")):
        if text.startswith("<|channel>"):
            if not text.startswith("<|channel>thought"):
                return ""
            _, separator, text = text.partition("<channel|>")
            if not separator:
                return ""
        else:
            text = text.removeprefix("<channel|>")
        text = text.strip()
    return text


def strip_ai_signature(text: str) -> str:
    for language in LANGUAGES:
        body, separator, model = text.rpartition(tr("signature", language=language))
        if separator and model and "\n" not in model:
            return body
    return text


def format_reply(text: str, model: str, signature: bool = True, label: str = "", *, language="en") -> str:
    body = strip_ai_signature(text.strip())
    if label:
        body = label + "\n" + body
    if signature:
        body += tr("signature", language=language) + (" ".join(model.split()) or "unknown")
    return body


def contains_internal_record(text: str) -> bool:
    """Recognize our internal source envelope, including prose/code-fence wrappers."""
    return bool(
        re.search(r'"source_message_id"\s*:', text)
        and re.search(r'"(?:speaker_id|telegram_id|automation|origin)"\s*:', text)
    )

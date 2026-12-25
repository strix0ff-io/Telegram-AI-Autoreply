"""Bot UI translations. Locale is scoped to one update, never to FSM lifetime."""

import json
from contextvars import ContextVar
from pathlib import Path

LANGUAGES = {"en": "English", "zh": "中文（简体）", "fr": "Français", "es": "Español", "ru": "Русский"}
DEFAULT_LANGUAGE = "en"
current_language = ContextVar("ui_language", default=DEFAULT_LANGUAGE)
CATALOGS = {
    code: json.loads((Path(__file__).parent / "locales" / f"{code}.json").read_text(encoding="utf-8"))
    for code in LANGUAGES
}


def tr(message_key: str, *, language: str | None = None, **values) -> str:
    locale = language or current_language.get()
    template = CATALOGS.get(locale, CATALOGS[DEFAULT_LANGUAGE]).get(
        message_key, CATALOGS[DEFAULT_LANGUAGE].get(message_key)
    )
    if template is None:
        raise KeyError(f"Missing translation: {message_key}")
    return template.format(**values)


def error_text(code, *, language: str | None = None) -> str:
    # Backend details may contain untrusted provider text. Display a translated safe
    # fallback for unknown errors, rather than exposing arbitrary response bodies.
    code = str(code)
    key = "error." + code
    if key not in CATALOGS[DEFAULT_LANGUAGE]:
        if code.startswith("provider_http_") and code.removeprefix("provider_http_").isdigit():
            return tr("error.provider_http", language=language, status=code.removeprefix("provider_http_"))
        key = "error.unexpected"
    return tr(key, language=language)


def state_text(value: str, *, language: str | None = None) -> str:
    key = "state." + value
    return tr(key if key in CATALOGS[DEFAULT_LANGUAGE] else "state.unknown", language=language)


def setting_text(field: str, value) -> str:
    key = f"choice.{value}"
    if field in {"mode", "access_mode", "error_policy"} and key in CATALOGS[DEFAULT_LANGUAGE]:
        return tr(key)
    if isinstance(value, bool):
        return tr("yes" if value else "no")
    return str(value) if value is not None else "null"

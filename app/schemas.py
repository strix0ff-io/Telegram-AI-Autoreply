from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.defaults import DEFAULT_OWNER_PROMPTS, default_owner_prompt

PRESETS = {
    "lmstudio": "http://host.docker.internal:1234/v1",
    "ollama": "http://host.docker.internal:11434/v1",
    "compatible": "http://host.docker.internal:8080/v1",
    "llamacpp": "http://host.docker.internal:8080/v1",
    "vllm": "http://host.docker.internal:8001/v1",
}


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class OwnerSettings(StrictModel):
    language: Literal["en", "zh", "fr", "es", "ru"] = "en"
    enabled: bool = False
    mode: Literal["approval", "auto", "dry_run"] = "approval"
    access_mode: Literal["whitelist", "all"] = "whitelist"
    delay_min: float = Field(default=3.0, ge=0, le=300)
    delay_max: float = Field(default=5.0, ge=0, le=300)
    manual_pause_seconds: int = Field(default=180, ge=0, le=604800)
    rate_seconds: int = Field(default=15, ge=1, le=86400)
    typing: bool = False
    progress_indicator: bool = False
    ai_label: str = Field(default="", max_length=100)
    ai_signature: bool = True
    error_policy: Literal["silent", "notify_owner"] = "silent"
    provider: Literal["lmstudio", "ollama", "compatible", "llamacpp", "vllm"] = "lmstudio"
    base_url: str = Field(default=PRESETS["lmstudio"], max_length=300)
    model: str = Field(default="", max_length=200)
    temperature: float | None = Field(default=0.5, ge=0, le=2)
    top_p: float | None = Field(default=0.9, gt=0, le=1)
    max_output_tokens: int = Field(default=512, ge=16, le=8192)
    context_window: int = Field(default=16384, ge=2048, le=1048576)
    history_budget: int = Field(default=8000, ge=256, le=1000000)
    recent_messages: int = Field(default=30, ge=1, le=200)
    summaries: bool = True
    long_term_memory: bool = True
    timeout: float = Field(default=120.0, ge=5, le=300)
    owner_prompt: str = Field(default=DEFAULT_OWNER_PROMPTS["en"], max_length=4000)
    owner_prompt_is_default: bool = True
    owner_profile: str = Field(default="", max_length=4000)
    share_profile: bool = False
    retention_days: int = Field(default=365, ge=0, le=3650)

    @model_validator(mode="before")
    @classmethod
    def localize_default_prompt(cls, data):
        if not isinstance(data, dict):
            return data
        data = dict(data)
        if "owner_prompt_is_default" not in data:
            # Legacy settings have no provenance flag. Only exact built-in texts
            # count as defaults; empty, edited and other custom texts stay intact.
            data["owner_prompt_is_default"] = (
                "owner_prompt" not in data or data["owner_prompt"] in DEFAULT_OWNER_PROMPTS.values()
            )
        if data["owner_prompt_is_default"] is True:
            data["owner_prompt"] = default_owner_prompt(data.get("language", "en"))
        return data

    @model_validator(mode="after")
    def coherent(self):
        if self.delay_max < self.delay_min:
            raise ValueError("Maximum delay must not be less than minimum delay")
        if self.history_budget + self.max_output_tokens + 1024 > self.context_window:
            raise ValueError("History budget + reply budget + 1024 must fit within the context window")
        u = urlsplit(self.base_url)
        if u.scheme not in {"http", "https"} or not u.hostname or u.username or u.password:
            raise ValueError("Invalid provider URL")
        if u.query or u.fragment or u.path.rstrip("/") != "/v1":
            raise ValueError("The URL must end in /v1, with no query or fragment")
        return self


class ContactSettings(StrictModel):
    enabled: bool = True
    whitelisted: bool = False
    blacklisted: bool = False
    prompt: str = Field(default="", max_length=4000)
    share_profile: bool = False


class SettingsPatch(StrictModel):
    values: dict = Field(max_length=40)


class OwnerSettingsPatch(SettingsPatch):
    expected_revision: int | None = Field(default=None, ge=0)


class KeyInput(StrictModel):
    value: str = Field(max_length=2000)


class TestInput(StrictModel):
    text: str = Field(min_length=1, max_length=4000)


class FactInput(StrictModel):
    message_id: str = Field(max_length=36)


class ConfirmInput(StrictModel):
    confirm: bool = False


class CursorInput(StrictModel):
    offset: int = Field(ge=0, le=9223372036854775807)


class TelegramUpdateInput(StrictModel):
    update_id: int = Field(ge=0, le=9223372036854775807)
    business_connection: dict | None = None
    business_message: dict | None = None
    edited_business_message: dict | None = None
    deleted_business_messages: dict | None = None

    @model_validator(mode="after")
    def exactly_one_event(self):
        if (
            sum(
                getattr(self, name) is not None
                for name in (
                    "business_connection",
                    "business_message",
                    "edited_business_message",
                    "deleted_business_messages",
                )
            )
            != 1
        ):
            raise ValueError("exactly_one_business_event_required")
        return self

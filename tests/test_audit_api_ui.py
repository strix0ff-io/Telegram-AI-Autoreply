from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage

from app.schemas import OwnerSettings
from app.ui import create_router
from tests.test_ui import FakeTelegram, callback_update, message_update


@asynccontextmanager
async def local_ui(config, values=None):
    settings = OwnerSettings(**(values or {})).model_dump()
    calls = []

    async def call(method, path, **kwargs):
        calls.append((method, path, kwargs))
        if path == "/settings":
            if method == "PATCH":
                settings.update(kwargs["json"]["values"])
            return {"values": settings, "revision": 1, "has_api_key": False}
        if path == "/diagnostics":
            return {"connections": [], "conversations": 0}
        if path == "/models":
            return {
                "models": ["model-a"],
                "scope": {key: settings[key] for key in ("provider", "base_url")},
            }
        return {"deleted": True}

    backend = SimpleNamespace(call=AsyncMock(side_effect=call))
    telegram = FakeTelegram()
    bot = Bot(config.bot_token.get_secret_value(), session=telegram)
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(create_router(backend, config))
    try:
        yield dispatcher, bot, telegram, calls
    finally:
        await dispatcher.storage.close()
        await telegram.close()


async def test_ui_limits_astral_text_to_documented_character_limit(config):
    async with local_ui(config, {"owner_prompt": "😀" * 4000}) as (dispatcher, bot, telegram, _):
        await dispatcher.feed_update(bot, callback_update("preview"))
        rendered = telegram.calls[-1].text
        # Bot API documents a character limit. UTF-16 applies to entity offsets;
        # do not manufacture a stricter text limit without server evidence.
        assert len(rendered) <= 4096
        assert "😀" in rendered


async def test_destructive_confirmation_is_single_use(config):
    cid = "00000000-0000-0000-0000-000000000001"
    async with local_ui(config) as (dispatcher, bot, _, calls):
        await dispatcher.feed_update(bot, callback_update(f"confirm:clear:{cid}"))
        await dispatcher.feed_update(bot, callback_update(f"confirmed:clear:{cid}", uid=102))
        await dispatcher.feed_update(bot, callback_update(f"confirmed:clear:{cid}", uid=103))
        assert sum(method == "DELETE" for method, _, _ in calls) == 1


async def test_navigation_invalidates_pending_confirmation(config):
    cid = "00000000-0000-0000-0000-000000000001"
    async with local_ui(config) as (dispatcher, bot, _, calls):
        await dispatcher.feed_update(bot, callback_update(f"confirm:clear:{cid}"))
        await dispatcher.feed_update(bot, message_update("/cancel", uid=102))
        await dispatcher.feed_update(bot, callback_update(f"confirmed:clear:{cid}", uid=103))
        assert not any(method == "DELETE" for method, _, _ in calls)


async def test_model_selection_rejects_cache_from_previous_endpoint(config):
    async with local_ui(config) as (dispatcher, bot, _, calls):
        await dispatcher.feed_update(bot, callback_update("models"))
        await dispatcher.feed_update(bot, callback_update("preset:ollama", uid=102))
        await dispatcher.feed_update(bot, callback_update("model:0", uid=103))
        assert not any(
            method == "PATCH" and kwargs.get("json", {}).get("values") == {"model": "model-a"}
            for method, _, kwargs in calls
        )


@pytest.mark.parametrize(
    "method,path",
    [
        ("PATCH", "/api/v1/settings"),
        ("POST", "/api/v1/settings/reset"),
        ("PUT", "/api/v1/providers/key"),
        ("POST", "/api/v1/telegram/updates"),
        ("GET", "/api/v1/jobs"),
        ("GET", "/api/v1/diagnostics"),
        ("GET", "/api/v1/context/unknown"),
        ("POST", "/api/v1/conversations/unknown/import"),
    ],
)
async def test_sensitive_api_routes_reject_missing_auth(client, method, path):
    response = await client.request(method, path, headers={"Authorization": ""}, json={})
    assert response.status_code == 401


async def test_settings_reject_invalid_surrogate_with_safe_validation(client):
    response = await client.patch(
        "/api/v1/settings",
        content=r'{"values":{"owner_prompt":"bad\ud800text"}}',
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert "bad" not in response.text


async def test_model_selection_snapshot_cannot_overwrite_new_settings(client):
    snapshot = (await client.get("/api/v1/settings")).json()
    response = await client.patch("/api/v1/settings", json={"values": {"model": "new-model"}})
    assert response.status_code == 200
    response = await client.patch(
        "/api/v1/settings",
        json={"values": {"model": "old-model"}, "expected_revision": snapshot["revision"]},
    )
    assert response.status_code == 409
    assert (await client.get("/api/v1/settings")).json()["values"]["model"] == "new-model"

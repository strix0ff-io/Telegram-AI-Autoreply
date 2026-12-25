import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Update
from aiogram.utils.serialization import deserialize_telegram_object_to_python
from pydantic_core import PydanticSerializationError

from app.bot import poll_updates
from tests.conftest import business_update


def preview_update(edited=False, nested=False):
    raw = business_update(42, edited=edited).model_dump(mode="json", by_alias=True, exclude_none=True)
    message = raw["edited_business_message" if edited else "business_message"]
    target = message
    if nested:
        target = dict(message, message_id=2, text="Quoted link")
        message["reply_to_message"] = target
    target["link_preview_options"] = {"url": "https://example.com/", "is_disabled": False}
    return Update.model_validate(raw)


@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize("nested", [False, True])
async def test_link_preview_update_reaches_backend_and_advances_cursor(client, edited, nested):
    update = preview_update(edited, nested)
    # Reproduce the exact crash with partially specified nested LinkPreviewOptions.
    with pytest.raises(PydanticSerializationError):
        update.model_dump(mode="json", by_alias=True, exclude_none=True)
    delivered = []

    async def call(method, path, **kwargs):
        if "json" in kwargs:
            json.dumps(kwargs["json"])  # Must already be a real JSON-compatible payload.
        response = await client.request(method, "/api/v1" + path, **kwargs)
        response.raise_for_status()
        if method == "POST":
            delivered.append(kwargs["json"])
        return response.json()

    bot = SimpleNamespace(get_updates=AsyncMock(side_effect=[[update], asyncio.CancelledError()]))
    with pytest.raises(asyncio.CancelledError):
        await poll_updates(SimpleNamespace(set=AsyncMock()), SimpleNamespace(call=call), bot, None)
    assert len(delivered) == 1
    forwarded = Update.model_validate(delivered[0])
    message = forwarded.edited_business_message if edited else forwarded.business_message
    preview = message.reply_to_message.link_preview_options if nested else message.link_preview_options
    assert preview.url == "https://example.com/" and preview.is_disabled is False
    assert message.from_user.id == 222
    assert (await client.get("/api/v1/telegram/cursor")).json()["offset"] == 43
    assert bot.get_updates.await_args_list[-1].kwargs["offset"] == 43


async def test_unexpected_serialization_error_retries_same_update_without_ack(monkeypatch, caplog):
    update = preview_update()
    offset = 42
    actions = []

    async def call(method, path, **kwargs):
        nonlocal offset
        if method == "GET":
            return {"offset": offset}
        actions.append((method, path))
        if method == "PUT":
            offset = kwargs["json"]["offset"]
        return {}

    def serialize(obj):
        if serialize.first:
            serialize.first = False
            raise RuntimeError("PRIVATE UPDATE CONTENT MUST NEVER BE LOGGED")
        return deserialize_telegram_object_to_python(obj)

    serialize.first = True
    monkeypatch.setattr("app.bot.deserialize_telegram_object_to_python", serialize)
    sleep = AsyncMock()
    monkeypatch.setattr("app.bot.asyncio.sleep", sleep)
    bot = SimpleNamespace(get_updates=AsyncMock(side_effect=[[update], [update], asyncio.CancelledError()]))
    with pytest.raises(asyncio.CancelledError):
        await poll_updates(SimpleNamespace(set=AsyncMock()), SimpleNamespace(call=call), bot, None)
    assert [c.kwargs["offset"] for c in bot.get_updates.await_args_list] == [42, 42, 43]
    assert actions == [("POST", "/telegram/updates"), ("PUT", "/telegram/cursor")]
    assert "polling_update_failed update_id=42 error_type=RuntimeError" in caplog.text
    assert "PRIVATE UPDATE" not in caplog.text
    sleep.assert_awaited_once_with(3)


async def test_dispatch_failure_does_not_ack_or_stop_poller(monkeypatch):
    update = business_update(42).model_dump(mode="json", by_alias=True, exclude_none=True)
    update = Update.model_validate({"update_id": 42, "message": update["business_message"]})
    backend = SimpleNamespace(call=AsyncMock(return_value={"offset": 42}))
    dispatcher = SimpleNamespace(feed_update=AsyncMock(side_effect=[ValueError("handler failed"), None]))
    bot = SimpleNamespace(get_updates=AsyncMock(side_effect=[[update], [update], asyncio.CancelledError()]))
    monkeypatch.setattr("app.bot.asyncio.sleep", AsyncMock())
    with pytest.raises(asyncio.CancelledError):
        await poll_updates(SimpleNamespace(set=AsyncMock()), backend, bot, dispatcher)
    assert dispatcher.feed_update.await_count == 2
    writes = [c for c in backend.call.await_args_list if c.args[0] == "PUT"]
    assert len(writes) == 1 and writes[0].kwargs["json"] == {"offset": 43}

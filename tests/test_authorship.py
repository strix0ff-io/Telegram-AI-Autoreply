from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetMyName, SetMyName

from app.i18n import LANGUAGES, tr
from tests.conftest import business_update, enable
from tests.test_ui import callback_update, message_update, ui_fixture
from tests.test_worker import run_all, worker


@pytest.mark.parametrize("language", LANGUAGES)
async def test_authorship_section_explains_native_and_text_signatures(client, config, language):
    await client.patch("/api/v1/settings", json={"values": {"language": language}})
    async with ui_fixture(client, config) as (dispatcher, bot, telegram):
        await dispatcher.feed_update(bot, message_update())
        assert any(
            button.callback_data == "authorship" and button.text == tr("authorship_button", language=language)
            for row in telegram.calls[-1].reply_markup.inline_keyboard
            for button in row
        )
        await dispatcher.feed_update(bot, callback_update("authorship"))
        page = telegram.calls[-1]
        assert page.text == tr(
            "authorship_page",
            language=language,
            name="TestAssistant",
            signature=tr("yes", language=language),
            label="—",
        )
        callbacks = {button.callback_data for row in page.reply_markup.inline_keyboard for button in row}
        assert {"authorship:name", "edit:ai_signature", "edit:ai_label"} <= callbacks
        assert not any(isinstance(call, SetMyName) for call in telegram.calls)
        assert next(call for call in telegram.calls if isinstance(call, GetMyName)).language_code == ""


@pytest.mark.parametrize("name", ["My Assistant", "Мой помощник", "A" * 64, "🤖 Помощник"])
async def test_owner_can_change_default_bot_name_from_menu(client, config, name):
    before = (await client.get("/api/v1/settings")).json()["values"]
    async with ui_fixture(client, config) as (dispatcher, bot, telegram):
        await dispatcher.feed_update(bot, callback_update("authorship:name"))
        assert "TestAssistant" in telegram.calls[-1].text
        await dispatcher.feed_update(bot, message_update("  " + name + "  ", uid=102))
        changes = [call for call in telegram.calls if isinstance(call, SetMyName)]
        assert len(changes) == 1
        assert changes[0].name == name and changes[0].language_code == ""
        assert telegram.bot_name == name
        assert name in telegram.calls[-1].text
        assert (await client.get("/api/v1/settings")).json()["values"] == before


@pytest.mark.parametrize("name", ["/empty", "   ", "A" * 65, "First\nSecond", "A\tB", "\u200b"])
async def test_invalid_name_does_not_rename_bot_and_can_be_corrected(client, config, name):
    async with ui_fixture(client, config) as (dispatcher, bot, telegram):
        await dispatcher.feed_update(bot, callback_update("authorship:name"))
        await dispatcher.feed_update(bot, message_update(name, uid=102))
        assert telegram.calls[-1].text == tr("bot_name_invalid", language="en")
        assert not any(isinstance(call, SetMyName) for call in telegram.calls)
        await dispatcher.feed_update(bot, message_update("Valid Name", uid=103))
        assert telegram.bot_name == "Valid Name"


async def test_cancel_name_edit_and_unauthorized_users_cannot_rename(client, config):
    async with ui_fixture(client, config) as (dispatcher, bot, telegram):
        await dispatcher.feed_update(bot, callback_update("authorship:name", user=999))
        await dispatcher.feed_update(bot, message_update("Untrusted Name", user=999, uid=102))
        assert not any(isinstance(call, (GetMyName, SetMyName)) for call in telegram.calls)
        await dispatcher.feed_update(bot, callback_update("authorship:name", uid=103))
        await dispatcher.feed_update(bot, callback_update("authorship", uid=104))
        await dispatcher.feed_update(bot, message_update("Cancelled Name", uid=105))
        assert not any(isinstance(call, SetMyName) for call in telegram.calls)
        assert telegram.bot_name == "TestAssistant"


async def test_read_name_failure_does_not_expose_telegram_error(client, config, monkeypatch):
    async with ui_fixture(client, config) as (dispatcher, bot, telegram):
        monkeypatch.setattr(
            bot,
            "get_my_name",
            AsyncMock(
                side_effect=TelegramNetworkError(
                    method=GetMyName(),
                    message="PRIVATE_TELEGRAM_ERROR",
                )
            ),
        )
        await dispatcher.feed_update(bot, callback_update("authorship"))
        assert telegram.calls[-1].text == tr("bot_name_unavailable", language="en")
        assert "PRIVATE_TELEGRAM_ERROR" not in telegram.calls[-1].text


async def test_unconfirmed_name_change_can_be_retried_without_exposing_error(client, config, monkeypatch):
    async with ui_fixture(client, config) as (dispatcher, bot, telegram):
        await dispatcher.feed_update(bot, callback_update("authorship:name"))
        original = bot.set_my_name
        failed = AsyncMock(
            side_effect=TelegramNetworkError(
                method=SetMyName(name="New Name"),
                message="PRIVATE_TELEGRAM_ERROR",
            )
        )
        monkeypatch.setattr(bot, "set_my_name", failed)
        await dispatcher.feed_update(bot, message_update("New Name", uid=102))
        assert failed.await_count == 1
        assert telegram.calls[-1].text == tr("bot_name_save_failed", language="en")
        monkeypatch.setattr(bot, "set_my_name", original)
        await dispatcher.feed_update(bot, message_update("New Name", uid=103))
        assert telegram.bot_name == "New Name"


async def test_text_signature_can_be_disabled_and_label_changed_from_menu(
    client,
    config,
    events,
    db,
    redis,
    telegram,
):
    await enable(db, ai_signature=True)
    async with ui_fixture(client, config) as (dispatcher, bot, session):
        await dispatcher.feed_update(bot, callback_update("authorship"))
        await dispatcher.feed_update(bot, callback_update("edit:ai_signature", uid=102))
        assert any(
            button.callback_data == "set:ai_signature:false"
            for row in session.calls[-1].reply_markup.inline_keyboard
            for button in row
        )
        await dispatcher.feed_update(bot, callback_update("set:ai_signature:false", uid=103))
        await dispatcher.feed_update(bot, callback_update("edit:ai_label", uid=104))
        await dispatcher.feed_update(bot, message_update("Мой AI", uid=105))
        assert not any(isinstance(call, SetMyName) for call in session.calls)
    await events.ingest(business_update())
    w, _ = worker(db, redis, telegram, AsyncMock(return_value="Ответ"))
    await run_all(w)
    telegram.send_message.assert_awaited_once()
    assert telegram.send_message.call_args.kwargs["text"] == "Мой AI\nОтвет"
    assert telegram.send_message.call_args.kwargs["business_connection_id"] == "bc-1"

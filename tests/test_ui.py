from contextlib import asynccontextmanager

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageText,
    GetMyName,
    SendMessage,
    SetMyName,
)
from aiogram.types import BotName, Message, Update

from app.client import Backend
from app.models import now
from app.ui import create_router
from tests.conftest import business_update, get_cv


class FakeTelegram(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.bot_name = "TestAssistant"

    async def close(self):
        return None

    async def make_request(self, bot, method, timeout=None):  # noqa: ASYNC109 - aiogram protocol
        self.calls.append(method)
        if isinstance(method, GetMyName):
            return BotName(name=self.bot_name)
        if isinstance(method, SetMyName):
            self.bot_name = method.name
            return True
        if isinstance(method, (AnswerCallbackQuery, DeleteMessage)):
            return True
        if isinstance(method, (SendMessage, EditMessageText)):
            return Message.model_validate(
                {
                    "message_id": 100,
                    "date": int(now().timestamp()),
                    "chat": {"id": 111, "type": "private"},
                    "text": method.text,
                }
            )
        raise AssertionError(type(method).__name__)

    async def stream_content(self, *args, **kwargs):
        yield b""


@asynccontextmanager
async def ui_fixture(client, config):
    backend = Backend(config)
    await backend.http.aclose()
    backend.http = client
    session = FakeTelegram()
    bot = Bot(config.bot_token.get_secret_value(), session=session)
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(create_router(backend, config))
    yield dispatcher, bot, session
    await dispatcher.storage.close()
    await session.close()


def message_update(text="/menu", user=111, uid=100):
    return Update.model_validate(
        {
            "update_id": uid,
            "message": {
                "message_id": uid,
                "date": int(now().timestamp()),
                "chat": {"id": user, "type": "private"},
                "from": {"id": user, "is_bot": False, "first_name": "Owner"},
                "text": text,
            },
        }
    )


def callback_update(data, user=111, uid=101):
    return Update.model_validate(
        {
            "update_id": uid,
            "callback_query": {
                "id": f"cb-{uid}",
                "chat_instance": "1",
                "from": {"id": user, "is_bot": False, "first_name": "Owner"},
                "data": data,
                "message": {
                    "message_id": 100,
                    "date": int(now().timestamp()),
                    "chat": {"id": user, "type": "private"},
                },
            },
        }
    )


async def test_menu_and_every_main_section(client, config):
    async with ui_fixture(client, config) as (dispatcher, bot, telegram):
        await dispatcher.feed_update(bot, message_update())
        menu = telegram.calls[-1]
        assert "Telegram-AI-Autoreply" in menu.text
        callbacks = [b.callback_data for row in menu.reply_markup.inline_keyboard for b in row]
        for i, data in enumerate(callbacks):
            await dispatcher.feed_update(bot, callback_update(data, uid=200 + i))
            answer = telegram.calls[-1]
            assert isinstance(answer, (EditMessageText, SendMessage))
            assert "Could not complete" not in answer.text
            for row in answer.reply_markup.inline_keyboard:
                for button in row:
                    assert len(button.callback_data.encode()) <= 64


async def test_unauthorized_ui(client, config):
    async with ui_fixture(client, config) as (dispatcher, bot, telegram):
        await dispatcher.feed_update(bot, message_update(user=999))
        assert not telegram.calls
        await dispatcher.feed_update(bot, callback_update("set:enabled:true", user=999))
        assert telegram.calls[-1].text == "Access denied"
        assert not (await client.get("/api/v1/settings")).json()["values"]["enabled"]


async def test_fsm_text_input_and_boolean_callback(client, config):
    async with ui_fixture(client, config) as (dispatcher, bot, telegram):
        await dispatcher.feed_update(bot, callback_update("edit:owner_prompt"))
        await dispatcher.feed_update(bot, message_update("Коротко, без обещаний", uid=102))
        assert (await client.get("/api/v1/settings")).json()["values"][
            "owner_prompt"
        ] == "Коротко, без обещаний"
        await dispatcher.feed_update(bot, callback_update("set:enabled:true", uid=103))
        assert (await client.get("/api/v1/settings")).json()["values"]["enabled"]


async def test_contact_menu_callbacks_fit_and_clear_requires_confirmation(client, config, events, db):
    await events.ingest(business_update())
    cv = await get_cv(db)
    async with ui_fixture(client, config) as (dispatcher, bot, telegram):
        await dispatcher.feed_update(bot, callback_update(f"contact:{cv.id}"))
        for row in telegram.calls[-1].reply_markup.inline_keyboard:
            for button in row:
                assert len(button.callback_data.encode()) <= 64
        await dispatcher.feed_update(bot, callback_update(f"confirm:clear:{cv.id}", uid=102))
        assert "Please confirm" in telegram.calls[-1].text
        assert (await client.get(f"/api/v1/conversations/{cv.id}")).json()["messages"] == 1
        await dispatcher.feed_update(bot, callback_update(f"confirmed:clear:{cv.id}", uid=103))
        assert (await client.get(f"/api/v1/conversations/{cv.id}")).json()["messages"] == 0

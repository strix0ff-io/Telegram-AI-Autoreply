import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram.types import BusinessBotRights, BusinessConnection, Message, User
from cryptography.fernet import Fernet
from redis.asyncio import Redis
from sqlalchemy import select

from app.api import create_app
from app.config import Config
from app.db import Database
from app.events import EventService
from app.models import Base, Conversation, Job, Owner, now
from app.schemas import OwnerSettings


@pytest.fixture
def config():
    return Config(
        _env_file=None,
        bot_token="123456:TEST_TOKEN_NOT_REAL",
        owner_telegram_id=111,
        internal_api_key="test-only-" + "x" * 40,
        encryption_key=Fernet.generate_key().decode(),
        postgres_password="test",
        database_url=os.getenv(
            "TEST_DATABASE_URL", "postgresql+asyncpg://test:test@127.0.0.1:55432/autoreply_test"
        ),
        redis_url=os.getenv("TEST_REDIS_URL", "redis://127.0.0.1:56379/15"),
        llm_allowed_origins="http://127.0.0.1:1234,http://127.0.0.1:11434",
        llm_base_url="http://127.0.0.1:1234/v1",
    )


def connection(enabled=True, can_reply=True, owner_id=111, cid="bc-1"):
    return BusinessConnection(
        id=cid,
        user=User(id=owner_id, is_bot=False, first_name="Owner"),
        user_chat_id=owner_id,
        date=now(),
        is_enabled=enabled,
        rights=BusinessBotRights(can_reply=can_reply),
    )


@pytest.fixture
def telegram():
    bot = SimpleNamespace(
        get_business_connection=AsyncMock(return_value=connection()),
        send_chat_action=AsyncMock(return_value=True),
        send_message=AsyncMock(),
        send_sticker=AsyncMock(),
        get_sticker_set=AsyncMock(
            return_value=SimpleNamespace(
                stickers=[
                    SimpleNamespace(
                        file_id="thinking-duck-file",
                        file_unique_id="AgADAgEAAladvQo",
                        is_animated=True,
                    )
                ]
            )
        ),
        edit_message_text=AsyncMock(),
        delete_business_messages=AsyncMock(return_value=True),
    )
    bot.send_message.return_value = Message.model_validate(
        {
            "message_id": 900,
            "date": int(now().timestamp()),
            "chat": {"id": 222, "type": "private"},
            "from": {"id": 111, "is_bot": False, "first_name": "Owner"},
            "text": "answer",
        }
    )
    bot.edit_message_text.return_value = bot.send_message.return_value
    bot.send_sticker.return_value = bot.send_message.return_value
    return bot


@pytest.fixture
async def db(config):
    result = Database(config)
    async with result.engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all)
        await c.run_sync(Base.metadata.create_all)
    await result.bootstrap()
    yield result
    await result.engine.dispose()


@pytest.fixture
async def redis(config):
    result = Redis.from_url(config.redis_url)
    await result.flushdb()
    yield result
    await result.aclose()


@pytest.fixture
def events(db, redis, telegram):
    return EventService(db, telegram, redis)


@pytest.fixture
async def client(config, db, redis, telegram):
    app = create_app(config, db, telegram, redis)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": f"Bearer {config.internal_api_key.get_secret_value()}"},
        ) as c:
            yield c


def business_update(
    update_id=1,
    mid=1,
    contact=222,
    sender=None,
    text="Привет",
    edited=False,
    connection_id="bc-1",
    date=None,
    **extra,
):
    from aiogram.types import Update

    sender = contact if sender is None else sender
    body = {
        "message_id": mid,
        "business_connection_id": connection_id,
        "date": date or int(now().timestamp()),
        "chat": {"id": contact, "type": "private", "first_name": "Контакт"},
        "from": {"id": sender, "first_name": "Участник", "is_bot": False},
        "text": text,
        **extra,
    }
    if edited:
        body["edit_date"] = int(now().timestamp())
    return Update.model_validate(
        {"update_id": update_id, "edited_business_message" if edited else "business_message": body}
    )


async def enable(db, **values):
    async with db.transaction() as s:
        owner = await s.get(Owner, 111)
        owner.settings = OwnerSettings(
            **(
                owner.settings
                | {
                    "enabled": True,
                    "access_mode": "all",
                    "mode": "auto",
                    "model": "test-model",
                    "delay_min": 0.0,
                    "delay_max": 0.0,
                    "ai_signature": False,
                }
                | values
            )
        ).model_dump()


async def get_cv(db, contact=222):
    async with db.sessions() as s:
        return await s.scalar(select(Conversation).where(Conversation.contact_id == contact))


async def due_jobs(db):
    async with db.transaction() as s:
        for j in (await s.scalars(select(Job))).all():
            j.due_at = now()

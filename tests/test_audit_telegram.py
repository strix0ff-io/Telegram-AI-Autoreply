import asyncio
import gc
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendSticker
from aiogram.types import Update
from sqlalchemy import select

from app.indicator import THINKING_DUCK_ID
from app.llm import LLMError
from app.models import Conversation, Fact, Job, Message, Summary, now
from app.worker import Worker
from tests.conftest import business_update, connection, due_jobs, enable, get_cv
from tests.test_worker import run_all, worker


async def test_slot_contention_does_not_spend_generation_retry_budget(events, db, redis, telegram):
    await enable(db)
    await events.ingest(business_update())
    for index in range(db.config.llm_parallelism):
        await redis.set(f"llm:slot:{index}", "other-worker", ex=60)
    w, provider = worker(
        db, redis, telegram, AsyncMock(side_effect=[LLMError("provider_timeout", True), "Ответ"])
    )
    for _ in range(4):
        await due_jobs(db)
        await run_all(w)
    async with db.sessions() as s:
        job = await s.scalar(select(Job))
        assert job.state == "pending" and job.error == "llm_busy"
        assert job.attempts == 0
    provider.generate.assert_not_called()
    for index in range(db.config.llm_parallelism):
        await redis.delete(f"llm:slot:{index}")
    await due_jobs(db)
    await run_all(w)
    async with db.sessions() as s:
        job = await s.scalar(select(Job))
        assert job.state == "pending" and job.attempts == 1
    await due_jobs(db)
    await run_all(w)
    telegram.send_message.assert_awaited_once()
    assert provider.generate.await_count == 2


@pytest.mark.parametrize("age_hours,expected", [(1, "sent"), (25, "cancelled")])
async def test_edit_before_original_preserves_incoming_time_and_reply_window(
    events, db, redis, telegram, age_hours, expected
):
    await enable(db)
    original_time = int((now() - timedelta(hours=age_hours)).timestamp())
    await events.ingest(business_update(2, edited=True, text="Исправленный вопрос", date=original_time))
    await events.ingest(business_update(1, text="Старая версия", date=original_time))
    cv = await get_cv(db)
    assert cv.last_incoming is not None
    assert int(cv.last_incoming.timestamp()) == original_time
    w, provider = worker(db, redis, telegram)
    await run_all(w)
    async with db.sessions() as s:
        job = await s.scalar(select(Job))
        assert job.state == expected
    if expected == "sent":
        telegram.send_message.assert_awaited_once()
        assert "Исправленный вопрос" in str(provider.generate.call_args)
        assert "Старая версия" not in str(provider.generate.call_args)
    else:
        telegram.send_message.assert_not_called()
        provider.generate.assert_not_called()


async def test_worker_observes_background_failures_without_raw_exception_output(
    db, redis, telegram, monkeypatch, caplog
):
    w = Worker(db, redis, telegram)
    failed = asyncio.Event()
    calls = iter(["synthetic-job"])

    async def claim():
        return next(calls, None)

    async def fail(_):
        failed.set()
        raise RuntimeError("SYNTHETIC_PRIVATE_EXCEPTION_CONTENT")

    monkeypatch.setattr(w, "claim", claim)
    monkeypatch.setattr(w, "process", fail)
    monkeypatch.setattr(w, "recover", AsyncMock())
    monkeypatch.setattr(w, "notifications", AsyncMock())
    monkeypatch.setattr(w, "retention", AsyncMock())
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    unhandled = []
    loop.set_exception_handler(lambda _, context: unhandled.append(context))
    try:
        task = asyncio.create_task(w.loop())
        await asyncio.wait_for(failed.wait(), 2)
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        gc.collect()
        await asyncio.sleep(0)
        assert not unhandled
        assert "worker_task_failed error_type=RuntimeError" in caplog.text
        assert "SYNTHETIC_PRIVATE_EXCEPTION_CONTENT" not in caplog.text
    finally:
        loop.set_exception_handler(previous_handler)


async def test_delayed_deletion_after_disconnect_erases_content_and_source_copies(events, db):
    await events.ingest(business_update(text="SYNTHETIC_DELETED_PRIVATE_CONTENT"))
    cv = await get_cv(db)
    async with db.transaction() as s:
        row = await s.scalar(select(Message))
        s.add(Fact(conversation_id=cv.id, message_id=row.id, speaker_id=222, quote=row.text))
        s.add(Summary(conversation_id=cv.id, revision=cv.revision, entries=[{"quote": row.text}]))
    await events.ingest(Update(update_id=3, business_connection=connection(enabled=False)))
    await events.ingest(
        Update.model_validate(
            {
                "update_id": 2,
                "deleted_business_messages": {
                    "business_connection_id": "bc-1",
                    "chat": {"id": 222, "type": "private"},
                    "message_ids": [1],
                },
            }
        )
    )
    async with db.sessions() as s:
        row = await s.scalar(select(Message))
        assert row.deleted and row.text == ""
        assert await s.scalar(select(Fact)) is None
        assert await s.get(Summary, cv.id) is None


async def test_lost_indicator_ack_echo_preserves_generation_and_confirms_cleanup_target(
    events, db, redis, telegram
):
    await enable(db, progress_indicator=True)
    await events.ingest(business_update())
    cv = await get_cv(db)
    telegram.send_sticker.side_effect = TelegramNetworkError(
        method=SendSticker(chat_id=222, sticker="synthetic-sticker"), message="synthetic lost ACK"
    )
    telegram.send_message.return_value = telegram.send_message.return_value.model_copy(
        update={"message_id": 901}
    )

    async def generate(_):
        await events.ingest(
            business_update(
                2,
                mid=900,
                sender=111,
                text=None,
                sticker={
                    "file_id": "synthetic-sticker",
                    "file_unique_id": THINKING_DUCK_ID,
                    "type": "regular",
                    "width": 512,
                    "height": 512,
                    "is_animated": True,
                    "is_video": False,
                },
                sender_business_bot={"id": 123456, "is_bot": True, "first_name": "Bot"},
            )
        )
        return "Сохранённый ответ"

    w, _ = worker(db, redis, telegram, generate)
    await run_all(w)
    assert (await get_cv(db)).revision == cv.revision
    telegram.send_message.assert_awaited_once()
    telegram.delete_business_messages.assert_awaited_once_with(
        business_connection_id="bc-1", message_ids=[900]
    )


async def test_retention_invalidates_generation_using_expired_context(events, db, redis, telegram):
    await enable(db, retention_days=1)
    await events.ingest(
        business_update(1, mid=1, date=int((now() - timedelta(days=3)).timestamp()), text="Истёкший секрет")
    )
    await events.ingest(business_update(2, mid=2, text="Что ты помнишь?"))
    cv = await get_cv(db)

    async def generate(_):
        await Worker(db, redis, telegram).retention()
        return "Ответ, использующий истёкший секрет"

    w, _ = worker(db, redis, telegram, generate)
    await run_all(w)
    telegram.send_message.assert_not_called()
    async with db.sessions() as s:
        assert await s.scalar(select(Message).where(Message.telegram_id == 1)) is None
        current = await s.get(Conversation, cv.id)
        assert current.revision > cv.revision


@pytest.mark.parametrize("actor", ["human", "other_bot", "contact", "old_attempt"])
async def test_sticker_recovery_does_not_claim_unowned_messages(events, db, actor):
    await events.ingest(business_update())
    cv = await get_cv(db)
    async with db.transaction() as s:
        row = await s.get(Conversation, cv.id)
        row.indicator_started_at = now()
    extra = {}
    if actor != "human":
        extra["sender_business_bot"] = {
            "id": 999999 if actor == "other_bot" else 123456,
            "is_bot": True,
            "first_name": "Synthetic",
        }
    await events.ingest(
        business_update(
            2,
            mid=900,
            sender=222 if actor == "contact" else 111,
            text=None,
            date=int((now() - timedelta(minutes=2)).timestamp()) if actor == "old_attempt" else None,
            sticker={
                "file_id": "synthetic",
                "file_unique_id": THINKING_DUCK_ID,
                "type": "regular",
                "width": 512,
                "height": 512,
                "is_animated": True,
                "is_video": False,
            },
            **extra,
        )
    )
    async with db.sessions() as s:
        assert (await s.get(Conversation, cv.id)).indicator_message_id is None
        row = await s.scalar(select(Message).where(Message.telegram_id == 900))
        assert row.source != "reply_indicator"

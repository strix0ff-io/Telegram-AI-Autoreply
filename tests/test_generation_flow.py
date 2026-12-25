import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage
from aiogram.types import Update
from sqlalchemy import select

from app.context import ContextEngine
from app.llm import LLMError
from app.models import Conversation, Job, Message, Owner, now
from app.schemas import OwnerSettings
from tests.conftest import business_update, due_jobs, enable, get_cv
from tests.test_worker import run_all, worker


@pytest.fixture(autouse=True)
def separate_sticker_and_answer_ids(telegram):
    telegram.send_message.return_value = telegram.send_message.return_value.model_copy(
        update={"message_id": 901}
    )


async def test_new_messages_cancel_slow_generation_and_latest_batch_gets_one_reply(
    events, db, redis, telegram
):
    await enable(db, progress_indicator=True)
    await events.ingest(business_update(text="Первая часть"))
    started, cancelled = asyncio.Event(), asyncio.Event()
    calls = []

    async def generate(messages):
        calls.append(messages)
        if len(calls) == 1:
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise
        return "Один ответ на все части"

    w, _ = worker(db, redis, telegram, generate)
    first = await w.claim()
    running = asyncio.create_task(w.process(first))
    await asyncio.wait_for(started.wait(), 2)
    await events.ingest(business_update(2, mid=2, text="Вторая часть"))
    await events.ingest(business_update(3, mid=3, text="Третья часть"))
    await asyncio.wait_for(running, 2)
    assert cancelled.is_set()
    await run_all(w)
    assert len(calls) == 2
    assert all(text in str(calls[-1]) for text in ("Первая часть", "Вторая часть", "Третья часть"))
    # One sticker survives superseded generations; the final text has its own message ID.
    telegram.send_sticker.assert_awaited_once()
    telegram.send_message.assert_awaited_once()
    telegram.edit_message_text.assert_not_called()
    assert telegram.send_message.call_args.kwargs["text"] == "Один ответ на все части"
    telegram.delete_business_messages.assert_awaited_once()
    async with db.sessions() as s:
        jobs = (await s.scalars(select(Job))).all()
        assert sorted(j.state for j in jobs) == ["cancelled", "cancelled", "sent"]


async def test_indicator_is_replaced_and_echoes_do_not_cancel_generation(events, db, redis, telegram):
    await enable(db, progress_indicator=True)
    await events.ingest(business_update())
    cv = await get_cv(db)
    original_revision = cv.revision

    async def generate(_):
        await events.ingest(
            business_update(
                2,
                mid=900,
                sender=111,
                text="🤔",
                sender_business_bot={"id": 123456, "is_bot": True, "first_name": "Bot"},
            )
        )
        await events.ingest(
            business_update(
                3,
                mid=900,
                sender=111,
                text="💭",
                edited=True,
                sender_business_bot={"id": 123456, "is_bot": True, "first_name": "Bot"},
            )
        )
        async with db.transaction() as s:
            current = await s.get(Conversation, cv.id)
            owner = await s.get(Owner, 111)
            assert current.revision == original_revision
            context = await ContextEngine().build(s, current, OwnerSettings(**owner.settings))
            assert "reply_indicator" not in str(context)
            assert all(m["role"] != "assistant" for m in context)
        return "Готово"

    w, _ = worker(db, redis, telegram, generate)
    await run_all(w)
    telegram.edit_message_text.assert_not_called()
    async with db.sessions() as s:
        cv = await s.get(Conversation, cv.id)
        assert cv.indicator_message_id is None and cv.indicator_started_at is None
        row = await s.scalar(select(Message).where(Message.telegram_id == 900))
        assert row.source == "reply_indicator" and row.deleted
        answer = await s.scalar(select(Message).where(Message.telegram_id == 901))
        assert (answer.text, answer.kind, answer.source) == ("Готово", "text", "send_result")
    # Telegram emits a final send echo: it must not change the conversation revision.
    await events.ingest(
        business_update(
            4,
            mid=901,
            sender=111,
            text="Готово",
            sender_business_bot={"id": 123456, "is_bot": True, "first_name": "Bot"},
        )
    )
    assert (await get_cv(db)).revision == original_revision


async def test_terminal_generation_error_removes_indicator(events, db, redis, telegram):
    await enable(db, progress_indicator=True)
    await events.ingest(business_update())
    w, _ = worker(db, redis, telegram, AsyncMock(side_effect=LLMError("provider_http_400")))
    await run_all(w)
    telegram.send_sticker.assert_awaited_once()
    telegram.send_message.assert_not_called()
    telegram.edit_message_text.assert_not_called()
    telegram.delete_business_messages.assert_awaited_once()
    assert (await get_cv(db)).indicator_message_id is None


@pytest.mark.parametrize("mode", ["dry_run", "approval"])
async def test_indicator_does_not_send_in_non_auto_modes(events, db, redis, telegram, mode):
    await enable(db, progress_indicator=True, mode=mode)
    await events.ingest(business_update())
    w, _ = worker(db, redis, telegram)
    await run_all(w)
    telegram.send_message.assert_not_called()
    telegram.send_sticker.assert_not_called()
    telegram.edit_message_text.assert_not_called()


async def test_indicator_survives_retry_without_second_send(events, db, redis, telegram):
    await enable(db, progress_indicator=True)
    await events.ingest(business_update())
    w, _ = worker(
        db, redis, telegram, AsyncMock(side_effect=[LLMError("provider_model_crashed", True), "ОК"])
    )
    await run_all(w)
    assert (await get_cv(db)).indicator_message_id == 900
    await due_jobs(db)
    await run_all(w)
    telegram.send_message.assert_awaited_once()
    telegram.send_sticker.assert_awaited_once()
    telegram.edit_message_text.assert_not_called()
    telegram.delete_business_messages.assert_awaited_once()


async def test_lost_final_send_ack_removes_only_sticker_and_never_resends_answer(events, db, redis, telegram):
    await enable(db, progress_indicator=True)
    await events.ingest(business_update())
    telegram.send_message.side_effect = TelegramNetworkError(
        method=SendMessage(chat_id=222, text="ОК"),
        message="lost ACK",
    )
    w, _ = worker(db, redis, telegram)
    await run_all(w)
    await w.recover()
    await run_all(w)
    telegram.send_message.assert_awaited_once()
    telegram.send_sticker.assert_awaited_once()
    telegram.edit_message_text.assert_not_called()
    telegram.delete_business_messages.assert_awaited_once_with(
        business_connection_id="bc-1",
        message_ids=[900],
    )
    async with db.sessions() as s:
        assert (await s.scalar(select(Job))).state == "unknown"
        assert (await s.scalar(select(Conversation))).indicator_message_id is None


async def test_expired_final_edit_intent_detaches_indicator(events, db, redis, telegram):
    await enable(db, progress_indicator=True)
    await events.ingest(business_update())
    async with db.transaction() as s:
        cv = await s.scalar(select(Conversation))
        cv.indicator_message_id, cv.indicator_started_at = 900, now()
        job = await s.scalar(select(Job))
        job.state, job.telegram_message_id, job.lease_until = "sending", 900, now() - timedelta(seconds=1)
    w, _ = worker(db, redis, telegram)
    await w.recover()
    await w.indicator.cleanup((await get_cv(db)).id)
    assert (await get_cv(db)).indicator_message_id is None
    telegram.delete_business_messages.assert_not_called()


async def test_waiting_sticker_is_exact_animated_duck_without_message_edits(events, db, redis, telegram):
    await enable(db, progress_indicator=True)
    await events.ingest(business_update())

    async def generate(_):
        await asyncio.sleep(3.1)
        return "Финал"

    w, _ = worker(db, redis, telegram, generate)
    await run_all(w)
    telegram.edit_message_text.assert_not_called()
    assert telegram.send_sticker.call_args.kwargs["sticker"] == "thinking-duck-file"
    telegram.get_sticker_set.assert_awaited_once_with("UtyaDuck")
    assert telegram.send_message.call_args.kwargs["text"] == "Финал"
    await asyncio.sleep(0.05)
    telegram.edit_message_text.assert_not_called()


async def test_indicator_deletion_echo_does_not_cancel_current_input(events, db, redis, telegram):
    await enable(db, progress_indicator=True)
    await events.ingest(business_update())
    cv = await get_cv(db)
    revision = cv.revision

    async def generate(_):
        await events.ingest(
            Update.model_validate(
                {
                    "update_id": 2,
                    "deleted_business_messages": {
                        "business_connection_id": "bc-1",
                        "chat": {"id": 222, "type": "private"},
                        "message_ids": [900],
                    },
                }
            )
        )
        assert (await get_cv(db)).revision == revision
        assert (await get_cv(db)).indicator_message_id is None
        return "Ответ после удаления индикатора"

    w, _ = worker(db, redis, telegram, generate)
    await run_all(w)
    telegram.send_sticker.assert_awaited_once()
    telegram.send_message.assert_awaited_once()
    async with db.sessions() as s:
        assert (await s.scalar(select(Job))).state == "sent"


async def test_sticker_lookup_failure_does_not_block_answer(events, db, redis, telegram):
    await enable(db, progress_indicator=True)
    await events.ingest(business_update())
    telegram.get_sticker_set.side_effect = OSError("unavailable")
    w, _ = worker(db, redis, telegram)
    await run_all(w)
    telegram.send_sticker.assert_not_called()
    telegram.send_message.assert_awaited_once()
    assert (await get_cv(db)).indicator_started_at is None
    async with db.sessions() as s:
        assert (await s.scalar(select(Job))).state == "sent"


async def test_cleanup_retry_deletes_only_sticker_without_resending_answer(events, db, redis, telegram):
    await enable(db, progress_indicator=True)
    await events.ingest(business_update())
    telegram.delete_business_messages.side_effect = [OSError("temporary"), True]
    w, _ = worker(db, redis, telegram)
    await run_all(w)
    assert (await get_cv(db)).indicator_message_id == 900
    await w.indicator.cleanup((await get_cv(db)).id)
    assert (await get_cv(db)).indicator_message_id is None
    telegram.send_message.assert_awaited_once()
    assert [c.kwargs["message_ids"] for c in telegram.delete_business_messages.call_args_list] == [
        [900],
        [900],
    ]
    async with db.sessions() as s:
        answer = await s.scalar(select(Message).where(Message.telegram_id == 901))
        assert answer.source == "send_result" and not answer.deleted

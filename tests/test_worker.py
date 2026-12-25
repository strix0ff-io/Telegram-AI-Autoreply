import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage
from sqlalchemy import select

from app.llm import LLMError
from app.models import Conversation, Job, Owner, now
from app.reply import format_reply
from app.worker import Worker
from tests.conftest import business_update, connection, due_jobs, enable


def worker(db, redis, telegram, generate=None):
    provider = AsyncMock()
    provider.generate = generate or AsyncMock(return_value="Пока не знаю точных результатов.")
    return Worker(db, redis, telegram, provider_factory=lambda *_: provider), provider


async def run_all(w):
    while jid := await w.claim():
        await w.process(jid)


async def test_send_once_and_echo_no_loop(events, db, redis, telegram):
    await enable(db)
    await events.ingest(business_update())
    w, p = worker(db, redis, telegram)
    await run_all(w)
    await events.ingest(
        business_update(
            2,
            mid=900,
            sender=111,
            text="answer",
            sender_business_bot={"id": 123456, "is_bot": True, "first_name": "Bot"},
        )
    )
    await run_all(w)
    assert telegram.send_message.await_count == p.generate.await_count == 1
    assert telegram.send_message.call_args.kwargs["business_connection_id"] == "bc-1"


@pytest.mark.parametrize("cached", [False, True])
async def test_internal_record_never_sent_even_from_cached_output(events, db, redis, telegram, cached):
    await enable(db)
    await events.ingest(business_update())
    broken = '{"source_message_id":"private-id","speaker_id":111,"quote":"hello"}'
    if cached:
        async with db.transaction() as s:
            job = await s.scalar(select(Job))
            job.output = broken
            job.state = "ready"
    w, _ = worker(db, redis, telegram, AsyncMock(return_value=broken))
    await run_all(w)
    telegram.send_message.assert_not_called()
    async with db.sessions() as s:
        job = await s.scalar(select(Job))
        assert job.state == "failed"
        assert job.error == "provider_internal_record"


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("label", ["", "AI assistant"])
async def test_reasoning_is_removed_before_signature_and_send(events, db, redis, telegram, cached, label):
    await enable(db, ai_signature=True, ai_label=label)
    await events.ingest(business_update())
    raw = "<|channel>thought\nPRIVATE_REASONING<channel|>Что случилось? :)"
    expected = format_reply("Что случилось? :)", "test-model", True, label)
    if cached:
        async with db.transaction() as s:
            job = await s.scalar(select(Job))
            # A previously generated draft already contains its signature.
            job.output = format_reply(raw, "test-model", True, label)
            job.state = "ready"
    w, p = worker(db, redis, telegram, AsyncMock(return_value=raw))
    await run_all(w)
    telegram.send_message.assert_awaited_once()
    assert telegram.send_message.call_args.kwargs["text"] == expected
    if cached:
        p.generate.assert_not_called()
    async with db.sessions() as s:
        job = await s.scalar(select(Job))
        assert job.state == "sent" and job.output == expected


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("raw", ["<|channel>thought\nPRIVATE_REASONING", "<|channel>thought\n<channel|>"])
async def test_unfinished_reasoning_is_never_sent(events, db, redis, telegram, cached, raw):
    await enable(db, ai_signature=True, ai_label="Assistant")
    await events.ingest(business_update())
    if cached:
        async with db.transaction() as s:
            job = await s.scalar(select(Job))
            job.output, job.state = format_reply(raw, "test-model", True, "Assistant"), "ready"
    w, _ = worker(db, redis, telegram, AsyncMock(return_value=raw))
    await run_all(w)
    telegram.send_message.assert_not_called()
    async with db.sessions() as s:
        job = await s.scalar(select(Job))
        assert (job.state, job.error) == ("failed", "provider_empty_or_oversize_completion")


async def test_debounce_only_latest_revision(events, db, redis, telegram):
    await enable(db)
    for i in range(1, 4):
        await events.ingest(business_update(i, mid=i, text=f"Часть {i}"))
    w, p = worker(db, redis, telegram)
    await run_all(w)
    assert telegram.send_message.await_count == 1
    payload = str(p.generate.call_args)
    assert all(f"Часть {i}" in payload for i in range(1, 4))


@pytest.mark.parametrize(
    "settings,contact",
    [
        ({"enabled": False}, {}),
        ({"access_mode": "whitelist"}, {}),
        ({}, {"blacklisted": True}),
        ({}, {"enabled": False}),
    ],
)
async def test_access_policy(events, db, redis, telegram, settings, contact):
    await enable(db, **settings)
    await events.ingest(business_update())
    async with db.transaction() as s:
        cv = await s.scalar(select(Conversation))
        cv.settings = contact
    w, p = worker(db, redis, telegram)
    await run_all(w)
    p.generate.assert_not_called()
    telegram.send_message.assert_not_called()


async def test_whitelisted_contact_allowed(events, db, redis, telegram):
    await enable(db, access_mode="whitelist")
    await events.ingest(business_update())
    async with db.transaction() as s:
        cv = await s.scalar(select(Conversation))
        cv.settings = {"whitelisted": True}
    w, _ = worker(db, redis, telegram)
    await run_all(w)
    telegram.send_message.assert_awaited_once()


@pytest.mark.parametrize("mode,state", [("approval", "awaiting_approval"), ("dry_run", "dry_run")])
async def test_approval_and_dry_run(events, db, redis, telegram, mode, state):
    await enable(db, mode=mode)
    await events.ingest(business_update())
    w, _ = worker(db, redis, telegram)
    await run_all(w)
    async with db.sessions() as s:
        assert (await s.scalar(select(Job))).state == state
    telegram.send_message.assert_not_called()


async def test_settings_changed_during_generation(events, db, redis, telegram):
    await enable(db)
    await events.ingest(business_update())

    async def generate(_):
        async with db.transaction() as s:
            row = await s.get(Owner, 111)
            row.settings = row.settings | {"enabled": False}
            row.settings_revision += 1
        return "Устаревший ответ"

    w, _ = worker(db, redis, telegram, generate)
    await run_all(w)
    telegram.send_message.assert_not_called()


async def test_new_input_during_generation_invalidates_draft(events, db, redis, telegram):
    await enable(db)
    await events.ingest(business_update())
    called = False

    async def generate(_):
        nonlocal called
        if not called:
            called = True
            await events.ingest(business_update(2, mid=2, text="Новая информация"))
        return "Актуальный ответ"

    w, _ = worker(db, redis, telegram, generate)
    await run_all(w)
    telegram.send_message.assert_awaited_once()


async def test_revocation_rechecked_before_send(events, db, redis, telegram):
    await enable(db)
    await events.ingest(business_update())
    telegram.get_business_connection.return_value = connection(can_reply=False)
    w, _ = worker(db, redis, telegram)
    await run_all(w)
    telegram.send_message.assert_not_called()


async def test_unknown_send_never_retried(events, db, redis, telegram):
    await enable(db)
    await events.ingest(business_update())
    telegram.send_message.side_effect = TelegramNetworkError(
        method=SendMessage(chat_id=222, text="x"), message="lost ACK"
    )
    w, _ = worker(db, redis, telegram)
    await run_all(w)
    await w.recover()
    await run_all(w)
    async with db.sessions() as s:
        assert (await s.scalar(select(Job))).state == "unknown"
    telegram.send_message.assert_awaited_once()


async def test_floodwait_is_safe_to_retry(events, db, redis, telegram):
    await enable(db)
    await events.ingest(business_update())
    sent = telegram.send_message.return_value
    telegram.send_message.side_effect = [
        TelegramRetryAfter(method=SendMessage(chat_id=222, text="x"), message="wait", retry_after=1),
        sent,
    ]
    w, p = worker(db, redis, telegram)
    await run_all(w)
    await due_jobs(db)
    await run_all(w)
    assert telegram.send_message.await_count == 2
    assert p.generate.await_count == 1


async def test_telegram_rejection_terminal(events, db, redis, telegram):
    await enable(db)
    await events.ingest(business_update())
    telegram.send_message.side_effect = TelegramBadRequest(
        method=SendMessage(chat_id=222, text="x"), message="bad"
    )
    w, _ = worker(db, redis, telegram)
    await run_all(w)
    async with db.sessions() as s:
        assert (await s.scalar(select(Job))).state == "failed"


async def test_provider_retry_is_bounded(events, db, redis, telegram):
    await enable(db)
    await events.ingest(business_update())
    generate = AsyncMock(side_effect=LLMError("provider_unavailable", True))
    w, _ = worker(db, redis, telegram, generate)
    for _ in range(5):
        await due_jobs(db)
        await run_all(w)
    assert generate.await_count == 3
    telegram.send_message.assert_not_called()


async def test_crash_recovery_does_not_resend_sending(events, db, redis, telegram):
    await enable(db)
    await events.ingest(business_update())
    async with db.transaction() as s:
        job = await s.scalar(select(Job))
        job.state, job.lease_until = "sending", now() - timedelta(seconds=1)
    w, _ = worker(db, redis, telegram)
    await w.recover()
    await run_all(w)
    async with db.sessions() as s:
        assert (await s.scalar(select(Job))).state == "unknown"
    telegram.send_message.assert_not_called()


async def test_generation_lease_recovers(events, db, redis, telegram):
    await enable(db)
    await events.ingest(business_update())
    async with db.transaction() as s:
        job = await s.scalar(select(Job))
        job.state, job.lease_until = "generating", now() - timedelta(seconds=1)
    w, _ = worker(db, redis, telegram)
    await w.recover()
    await run_all(w)
    telegram.send_message.assert_awaited_once()


async def test_parallel_conversations_and_no_duplicate_claim(events, db, redis, telegram):
    await enable(db)
    await events.ingest(business_update())
    await events.ingest(business_update(2, contact=333))

    async def reply(_):
        await asyncio.sleep(0.03)
        return "ОК"

    w, _ = worker(db, redis, telegram, reply)
    ids = await asyncio.gather(w.claim(), w.claim(), w.claim())
    assert len(set(j for j in ids if j)) == 2
    await asyncio.gather(*(w.process(j) for j in ids if j))
    assert telegram.send_message.await_count == 2

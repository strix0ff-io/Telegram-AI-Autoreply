import asyncio
from datetime import timedelta

from sqlalchemy import func, select

from app.locks import lease
from app.models import Fact, Job, Message, Owner, now
from app.worker import Worker
from tests.conftest import business_update, due_jobs, enable, get_cv
from tests.test_worker import run_all, worker


async def test_lease_renews_and_excludes_another_process(redis):
    async with lease(redis, "test-lease", seconds=1) as acquired:
        assert acquired
        await asyncio.sleep(1.15)
        assert await redis.get("test-lease")
        async with lease(redis, "test-lease", seconds=1) as second:
            assert not second
    assert not await redis.exists("test-lease")


async def test_lease_loss_cancels_work_and_preserves_successor(redis):
    async def operation():
        async with lease(redis, "test-lease", seconds=1):
            await asyncio.sleep(10)

    task = asyncio.create_task(operation())
    await asyncio.sleep(0.05)
    await redis.set("test-lease", "successor", ex=10)
    result = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(result[0], asyncio.CancelledError)
    assert await redis.get("test-lease") == b"successor"


async def test_retention_removes_source_copies(events, db, redis, telegram):
    await events.ingest(business_update())
    cv = await get_cv(db)
    async with db.transaction() as s:
        owner = await s.get(Owner, 111)
        owner.settings = owner.settings | {"retention_days": 1}
        m = await s.scalar(select(Message))
        m.sent_at = now() - timedelta(days=3)
        s.add(Fact(conversation_id=cv.id, message_id=m.id, speaker_id=222, quote=m.text))
    await Worker(db, redis, telegram).retention()
    async with db.sessions() as s:
        assert await s.scalar(select(func.count()).select_from(Message)) == 0
        assert await s.scalar(select(func.count()).select_from(Fact)) == 0


async def test_expired_reply_window_and_manual_pause(events, db, redis, telegram):
    await enable(db)
    await events.ingest(business_update(date=int((now() - timedelta(hours=25)).timestamp())))
    w, p = worker(db, redis, telegram)
    await run_all(w)
    p.generate.assert_not_called()
    await events.ingest(business_update(2, mid=2))
    await events.ingest(business_update(3, mid=3, sender=111))
    await run_all(w)
    telegram.send_message.assert_not_called()


async def test_rate_limit_defers_without_regeneration(events, db, redis, telegram):
    await enable(db)
    await events.ingest(business_update())
    w, p = worker(db, redis, telegram)
    await run_all(w)
    await events.ingest(business_update(2, mid=901))
    await run_all(w)
    assert p.generate.await_count == 1
    async with db.sessions() as s:
        job = await s.scalar(select(Job).where(Job.revision == 2))
        assert job.state == "pending" and job.due_at > now()


async def test_deletion_during_generation_prevents_send(events, db, redis, telegram):
    from aiogram.types import Update

    await enable(db)
    await events.ingest(business_update())

    async def generate(_):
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
        return "Не отправлять"

    w, _ = worker(db, redis, telegram, generate)
    await run_all(w)
    telegram.send_message.assert_not_called()


async def test_failed_generation_can_recover_once(events, db, redis, telegram):
    from unittest.mock import AsyncMock

    from app.llm import LLMError

    await enable(db)
    await events.ingest(business_update())
    w, p = worker(db, redis, telegram, AsyncMock(side_effect=[LLMError("provider_timeout", True), "Ответ"]))
    await run_all(w)
    await due_jobs(db)
    await run_all(w)
    assert p.generate.await_count == 2
    telegram.send_message.assert_awaited_once()

from datetime import timedelta

import pytest
from aiogram.types import Update
from sqlalchemy import func, select

from app.events import classify
from app.models import Connection, Conversation, Job, Message, now
from tests.conftest import business_update, connection, get_cv


@pytest.mark.parametrize("enabled,reply", [(True, True), (False, False), (True, False)])
async def test_business_connection(events, db, enabled, reply):
    await events.ingest(Update(update_id=1, business_connection=connection(enabled, reply)))
    async with db.sessions() as s:
        row = await s.get(Connection, "bc-1")
        assert (row.enabled, row.can_reply) == (enabled, reply)


async def test_foreign_owner_rejected(events, db):
    await events.ingest(Update(update_id=1, business_connection=connection(owner_id=999)))
    async with db.sessions() as s:
        assert await s.get(Connection, "bc-1") is None


async def test_incoming_dedup_and_isolation(events, db):
    first = business_update()
    await events.ingest(first)
    assert (await events.ingest(first))["duplicate"]
    await events.ingest(business_update(2))  # different update ID, same message
    await events.ingest(business_update(3, contact=333))
    async with db.sessions() as s:
        assert await s.scalar(select(func.count()).select_from(Message)) == 2
        assert await s.scalar(select(func.count()).select_from(Conversation)) == 2
        assert await s.scalar(select(func.count()).select_from(Job)) == 2


async def test_edit_and_out_of_order(events, db):
    await events.ingest(business_update(2, edited=True, text="Новая версия"))
    await events.ingest(business_update(1, text="Старая версия"))
    async with db.sessions() as s:
        row = await s.scalar(select(Message))
        assert row.text == "Новая версия" and row.edited_at


async def test_delete_before_message_tombstone(events, db):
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
    await events.ingest(business_update(1))
    async with db.sessions() as s:
        row = await s.scalar(select(Message))
        assert row.deleted and row.text == ""
        assert await s.scalar(select(func.count()).select_from(Job)) == 0


async def test_manual_observed_pauses(events, db):
    await events.ingest(business_update(sender=111))
    cv = await get_cv(db)
    assert cv.paused_until > now()
    async with db.sessions() as s:
        row = await s.scalar(select(Message))
        assert (row.sender_id, row.direction, row.automation) == (111, "outgoing", "manual_observed")
        assert await s.scalar(select(func.count()).select_from(Job)) == 0


@pytest.mark.parametrize(
    "sender,extra,expected",
    [
        (222, {}, ("incoming", "human")),
        (111, {}, ("outgoing", "manual_observed")),
        (444, {}, ("unknown", "unknown")),
        (
            111,
            {"sender_business_bot": {"id": 123456, "first_name": "bot", "is_bot": True}},
            ("outgoing", "automatic"),
        ),
        (222, {"sender_chat": {"id": -1, "type": "channel"}}, ("unknown", "unknown")),
        (111, {"is_from_offline": True}, ("outgoing", "automatic")),
    ],
)
def test_classify_numeric_identity(sender, extra, expected):
    assert classify(business_update(sender=sender, **extra).business_message, 111) == expected


async def test_caption_preserves_media_type(events, db):
    update = business_update(
        text=None,
        caption="Подпись",
        photo=[{"file_id": "f", "file_unique_id": "u", "width": 10, "height": 10}],
    )
    await events.ingest(update)
    async with db.sessions() as s:
        row = await s.scalar(select(Message))
        assert row.text == "Подпись" and row.kind == "photo"


async def test_old_connection_update_cannot_restore_rights(events, db):
    await events.ingest(Update(update_id=20, business_connection=connection(False, False)))
    await events.ingest(Update(update_id=10, business_connection=connection(True, True)))
    async with db.sessions() as s:
        assert not (await s.get(Connection, "bc-1")).enabled


async def test_chronology_uses_telegram_time(events, db):
    await events.ingest(business_update(1, mid=20))
    await events.ingest(business_update(2, mid=10, date=int((now() - timedelta(hours=1)).timestamp())))
    cv = await get_cv(db)
    assert now() - cv.last_incoming < timedelta(seconds=10)

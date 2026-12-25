import json
from datetime import timedelta
from unittest.mock import AsyncMock

from sqlalchemy import select

from app.models import Connection, Conversation, Job, Owner, now
from app.schemas import OwnerSettings
from tests.conftest import business_update, enable, get_cv
from tests.test_context_import import build
from tests.test_ui import callback_update, message_update, ui_fixture
from tests.test_worker import run_all, worker


async def test_approval_from_api_to_actual_worker(client, events, db, redis, telegram):
    await enable(db, mode="approval")
    await events.ingest(business_update())
    w, p = worker(db, redis, telegram)
    await run_all(w)
    jid = (await client.get("/api/v1/jobs")).json()["items"][0]["id"]
    assert (await client.post(f"/api/v1/jobs/{jid}/approve", json={"confirm": True})).status_code == 200
    await run_all(w)
    assert p.generate.await_count == telegram.send_message.await_count == 1
    assert (await client.get(f"/api/v1/jobs/{jid}")).json()["state"] == "sent"


async def test_private_api_cannot_read_other_owner(client, db):
    async with db.transaction() as s:
        s.add(Owner(id=999, settings=OwnerSettings().model_dump()))
        await s.flush()
        s.add(Connection(id="foreign", owner_id=999, user_chat_id=999, enabled=True, can_reply=True))
        await s.flush()
        cv = Conversation(owner_id=999, connection_id="foreign", contact_id=555, name="PRIVATE")
        s.add(cv)
        await s.flush()
        cid = cv.id
        s.add(
            Job(conversation_id=cid, revision=1, settings_revision=0, state="failed", error="FOREIGN_ERROR")
        )
    for suffix in ("", "/export"):
        assert (await client.get(f"/api/v1/conversations/{cid}{suffix}")).status_code == 404
    assert (await client.get(f"/api/v1/context/{cid}")).status_code == 404
    assert not (await client.get("/api/v1/conversations")).json()["items"]
    assert "FOREIGN_ERROR" not in (await client.get("/api/v1/diagnostics")).text


async def test_pin_and_edit_source_removes_stale_memory(client, events, db):
    await events.ingest(business_update(text="Я переезжаю в Германию"))
    cv = await get_cv(db)
    source = (await client.get(f"/api/v1/conversations/{cv.id}/export")).json()["messages"][0]["id"]
    assert (
        await client.post(f"/api/v1/context/{cv.id}/facts", json={"message_id": source})
    ).status_code == 200
    assert len((await client.get(f"/api/v1/conversations/{cv.id}")).json()["facts"]) == 1
    await events.ingest(business_update(2, edited=True, text="Я передумала"))
    assert not (await client.get(f"/api/v1/conversations/{cv.id}")).json()["facts"]


async def test_real_russian_fulltext_retrieves_old_source(events, db):
    await events.ingest(
        business_update(text="Я переезжаю в Германию", date=int((now() - timedelta(days=1)).timestamp()))
    )
    await events.ingest(business_update(2, mid=2, text="Куда я собиралась переезжать?"))
    async with db.transaction() as s:
        owner = await s.get(Owner, 111)
        owner.settings = owner.settings | {"recent_messages": 1, "summaries": False}
    result = await build(db, await get_cv(db))
    assert "Германию" in str(result)
    memory = json.loads(result[1]["content"].split("\n", 1)[1])
    assert memory[0]["speaker_id"] == 222


async def test_api_streaming_import_large_and_repeat(client, events, db):
    await events.ingest(business_update(mid=2000))
    cv = await get_cv(db)
    rows = [
        {
            "id": i,
            "type": "message",
            "from_id": "user111" if i % 2 else "user222",
            "date_unixtime": str(1700000000 + i),
            "text": f"Сообщение {i}",
        }
        for i in range(1, 1501)
    ]
    content = json.dumps({"type": "personal_chat", "id": 222, "messages": rows}, ensure_ascii=False).encode()

    async def chunks():
        for start in range(0, len(content), 8192):
            yield content[start : start + 8192]

    path = f"/api/v1/conversations/{cv.id}/import"
    first = await client.post(path, content=chunks(), headers={"Content-Type": "application/json"})
    assert first.status_code == 200 and first.json()["imported"] == 1500
    second = await client.post(path, content=chunks(), headers={"Content-Type": "application/json"})
    assert second.json()["duplicates"] == 1500
    assert (await client.get(f"/api/v1/conversations/{cv.id}")).json()["messages"] == 1501


async def test_import_unverifiable_owner_rejected(client, events, db):
    await events.ingest(business_update())
    cv = await get_cv(db)
    content = {
        "type": "personal_chat",
        "id": 222,
        "messages": [
            {
                "id": 20,
                "type": "message",
                "from_id": "user222",
                "date_unixtime": "1700000000",
                "text": "Hello",
            }
        ],
    }
    r = await client.post(f"/api/v1/conversations/{cv.id}/import", json=content)
    assert r.status_code == 422 and "unverifiable" in r.text


async def test_reset_clears_key_and_disables_autoreply(client):
    await client.put("/api/v1/providers/key", json={"value": "PRIVATE"})
    await client.patch("/api/v1/settings", json={"values": {"enabled": True}})
    assert (await client.post("/api/v1/settings/reset", json={"confirm": False})).status_code == 409
    assert (await client.post("/api/v1/settings/reset", json={"confirm": True})).status_code == 200
    settings = (await client.get("/api/v1/settings")).json()
    assert not settings["has_api_key"] and not settings["values"]["enabled"]


async def test_models_menu_selection_and_key_fsm(client, config, monkeypatch):
    monkeypatch.setattr("app.api.Provider.models", AsyncMock(return_value=["first", "chosen-model"]))
    async with ui_fixture(client, config) as (dispatcher, bot, telegram):
        await dispatcher.feed_update(bot, callback_update("models"))
        assert "Available models" in telegram.calls[-1].text
        await dispatcher.feed_update(bot, callback_update("model:1", uid=102))
        assert (await client.get("/api/v1/settings")).json()["values"]["model"] == "chosen-model"
        await dispatcher.feed_update(bot, callback_update("key", uid=103))
        await dispatcher.feed_update(bot, message_update("PRIVATE", uid=104))
        assert (await client.get("/api/v1/settings")).json()["has_api_key"]


async def test_api_invalid_secret_value_not_echoed(client):
    r = await client.put("/api/v1/providers/key", json={"value": {"credential": "PRIVATE_SENTINEL"}})
    assert r.status_code == 422 and "PRIVATE_SENTINEL" not in r.text


async def test_business_api_validates_shape_and_accepts_message(client):
    assert (await client.post("/api/v1/telegram/updates", json={"update_id": 1})).status_code == 422
    update = business_update()
    body = update.model_dump(mode="json", by_alias=True, exclude_none=True)
    r = await client.post("/api/v1/telegram/updates", json=body)
    assert r.status_code == 200 and r.json()["accepted"]
    assert (await client.post("/api/v1/telegram/updates", json=body)).json()["duplicate"]


async def test_incoming_bot_and_unknown_author_never_schedule(events, db):
    await events.ingest(business_update(sender=444))
    raw = business_update(2, mid=2).model_dump(mode="json", by_alias=True, exclude_none=True)
    raw["business_message"]["from"]["is_bot"] = True
    from aiogram.types import Update

    await events.ingest(Update.model_validate(raw))
    async with db.sessions() as s:
        assert not (await s.scalars(select(Job))).all()


async def test_polling_recovers_lower_id_after_long_inactivity(client, db):
    from app.models import Cursor

    await client.put("/api/v1/telegram/cursor", json={"offset": 200000})
    async with db.transaction() as s:
        cursor = await s.get(Cursor, 1)
        cursor.updated_at = now() - timedelta(days=8)
    assert (await client.get("/api/v1/telegram/cursor")).json()["offset"] == 0
    await client.put("/api/v1/telegram/cursor", json={"offset": 100})
    assert (await client.get("/api/v1/telegram/cursor")).json()["offset"] == 100


async def test_connection_permissions_after_update_id_epoch(events, db):
    from aiogram.types import Update

    from tests.conftest import connection

    await events.ingest(Update(update_id=10000, business_connection=connection()))
    async with db.transaction() as s:
        row = await s.get(Connection, "bc-1")
        row.updated_at = now() - timedelta(days=8)
    await events.ingest(Update(update_id=100, business_connection=connection(can_reply=False)))
    async with db.sessions() as s:
        assert not (await s.get(Connection, "bc-1")).can_reply


async def test_edit_after_id_epoch_uses_edit_timestamp(events, db):
    from app.models import Message

    await events.ingest(
        business_update(10000, text="Старый текст", date=int((now() - timedelta(days=8)).timestamp()))
    )
    await events.ingest(business_update(100, edited=True, text="Новая версия"))
    async with db.sessions() as s:
        assert (await s.scalar(select(Message))).text == "Новая версия"

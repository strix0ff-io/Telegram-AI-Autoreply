from datetime import datetime, timedelta

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import DBAPIError

from app.context import ContextEngine
from app.models import Conversation, Job, Message, Owner, now
from app.reply import AI_SIGNATURE, format_reply
from app.schemas import OwnerSettings
from tests.conftest import business_update, enable
from tests.test_worker import run_all, worker


def realistic_responses(telegram):
    base = telegram.send_message.return_value
    ids = iter([901, 1002, 2002])
    sticker_ids = iter([900, 1001, 2001])
    telegram.send_sticker.side_effect = lambda **kw: base.model_copy(
        update={"message_id": next(sticker_ids), "date": int(now().timestamp())}
    )
    telegram.send_message.side_effect = lambda **kw: base.model_copy(
        update={
            "message_id": next(ids),
            "text": kw["text"],
            "date": int(now().timestamp()),
        }
    )


async def next_input(events, db):
    async with db.transaction() as s:
        cv = await s.scalar(select(Conversation))
        cv.last_sent = now() - timedelta(seconds=60)
    await events.ingest(business_update(2, mid=1000, text="Следующий вопрос"))


async def test_integer_timestamps_and_consecutive_replies_preserve_both_answers(events, db, redis, telegram):
    await enable(db, progress_indicator=True)
    realistic_responses(telegram)
    await events.ingest(business_update())
    w, _ = worker(db, redis, telegram)
    await run_all(w)
    await next_input(events, db)
    await run_all(w)
    telegram.edit_message_text.assert_not_called()
    assert [c.kwargs["message_ids"] for c in telegram.delete_business_messages.call_args_list] == [
        [900],
        [1001],
    ]
    assert telegram.send_sticker.await_count == 2
    telegram.get_sticker_set.assert_awaited_once()
    async with db.sessions() as s:
        messages = (await s.scalars(select(Message).where(Message.telegram_id.in_([901, 1002])))).all()
        assert len(messages) == 2
        assert all(m.source == "send_result" and not m.deleted and m.text for m in messages)
        assert all(isinstance(m.sent_at, datetime) for m in messages)
        assert [j.state for j in (await s.scalars(select(Job))).all()] == ["sent", "sent"]


@pytest.mark.parametrize("old_state", ["sent", "unknown", "sending"])
async def test_stale_indicator_pointer_never_reuses_or_deletes_previous_reply(
    events, db, redis, telegram, old_state
):
    await enable(db, progress_indicator=True)
    realistic_responses(telegram)
    await events.ingest(business_update())
    w, _ = worker(db, redis, telegram)
    await run_all(w)
    async with db.transaction() as s:
        cv = await s.scalar(select(Conversation))
        cv.indicator_message_id, cv.indicator_started_at = 901, now()
        job = await s.scalar(select(Job))
        job.state = old_state
        if old_state != "sent":
            row = await s.scalar(select(Message).where(Message.telegram_id == 901))
            row.source, row.kind = "reply_indicator", "reply_indicator"
    await next_input(events, db)
    await run_all(w)
    telegram.edit_message_text.assert_not_called()
    assert [c.kwargs["message_ids"] for c in telegram.delete_business_messages.call_args_list] == [
        [900],
        [1001],
    ]
    async with db.sessions() as s:
        assert not (await s.scalar(select(Message).where(Message.telegram_id == 901))).deleted


async def test_database_failure_after_telegram_send_is_unknown_and_removes_only_sticker(
    events, db, redis, telegram
):
    await enable(db, progress_indicator=True)
    realistic_responses(telegram)
    await events.ingest(business_update())
    w, _ = worker(db, redis, telegram)
    raised = []

    def fail_ack_persistence(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO messages") and telegram.send_message.await_count and not raised:
            raised.append(True)
            raise DBAPIError(statement, {}, Exception("injected ACK persistence failure"), False)

    event.listen(db.engine.sync_engine, "before_cursor_execute", fail_ack_persistence)
    try:
        await run_all(w)
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", fail_ack_persistence)
    assert raised
    async with db.sessions() as s:
        assert (await s.scalar(select(Job))).state == "unknown"
        assert (await s.scalar(select(Conversation))).indicator_message_id is None
    telegram.delete_business_messages.assert_awaited_once_with(
        business_connection_id="bc-1",
        message_ids=[900],
    )
    await next_input(events, db)
    await run_all(w)
    telegram.edit_message_text.assert_not_called()
    assert [c.kwargs["message_ids"] for c in telegram.delete_business_messages.call_args_list] == [
        [900],
        [1001],
    ]


async def test_ai_signature_is_default_and_uses_selected_model(events, db, redis, telegram):
    assert OwnerSettings().ai_signature
    await enable(db, ai_signature=True, model="Selected-Model-Q8_0")
    await events.ingest(business_update())
    w, p = worker(db, redis, telegram)
    await run_all(w)
    text = telegram.send_message.call_args.kwargs["text"]
    assert text.endswith(AI_SIGNATURE + "Selected-Model-Q8_0")
    assert text.count(AI_SIGNATURE) == 1
    assert p.generate.await_count == 1


async def test_ai_signature_is_display_only_and_not_repeated_in_model_context(events, db):
    await events.ingest(business_update())
    display = format_reply("Обычный ответ", "Previous-Model")
    await events.ingest(business_update(2, mid=2, sender=111, text=display, is_from_offline=True))
    await events.ingest(business_update(3, mid=3, text="Ещё вопрос"))
    async with db.transaction() as s:
        cv = await s.scalar(select(Conversation))
        owner = await s.get(Owner, 111)
        context = await ContextEngine().build(s, cv, OwnerSettings(**owner.settings))
        assert any(m["content"] == "Обычный ответ" for m in context)
        assert AI_SIGNATURE not in str(context) and "Previous-Model" not in str(context)
        assert (await s.scalar(select(Message).where(Message.telegram_id == 2))).text == display

import random
from datetime import UTC, datetime, timedelta

from aiogram.types import BusinessConnection, Update
from aiogram.types import Message as TelegramMessage
from sqlalchemy import delete, select

from app.db import Database
from app.models import Connection, Conversation, Fact, Job, Message, Owner, Summary, UpdateReceipt, now
from app.schemas import OwnerSettings


def classify(m: TelegramMessage, owner_id: int) -> tuple[str, str]:
    sender = m.from_user
    if m.sender_chat or m.chat.type != "private" or m.chat.id == owner_id or not sender:
        return "unknown", "unknown"
    if m.sender_business_bot:
        return ("outgoing", "automatic") if sender.id == owner_id else ("unknown", "unknown")
    if sender.id == owner_id:
        return "outgoing", "automatic" if m.is_from_offline else "manual_observed"
    if sender.id == m.chat.id and not sender.is_bot:
        return "incoming", "human"
    return "unknown", "unknown"


def timestamp(value):
    return datetime.fromtimestamp(value, UTC) if isinstance(value, (int, float)) else value


async def save_connection(s, obj: BusinessConnection, owner_id: int, update_id: int = -1):
    if obj.user.id != owner_id:
        return None
    row = await s.get(Connection, obj.id, with_for_update=True)
    if row and row.owner_id != owner_id:
        return None
    if (
        row
        and update_id >= 0
        and row.last_update_id > update_id
        and row.updated_at > now() - timedelta(days=6)
    ):
        return row
    if not row:
        row = Connection(
            id=obj.id,
            owner_id=owner_id,
            user_chat_id=obj.user_chat_id,
            enabled=obj.is_enabled,
            can_reply=False,
        )
        s.add(row)
    row.enabled = obj.is_enabled
    row.can_reply = bool(obj.rights and obj.rights.can_reply)
    row.rights = obj.rights.model_dump(mode="json", exclude_none=True) if obj.rights else {}
    row.updated_at = now()
    if update_id >= 0:
        row.last_update_id = update_id
    return row


class EventService:
    def __init__(self, db: Database, telegram, redis):
        self.db, self.telegram, self.redis = db, telegram, redis

    async def ingest(self, update: Update) -> dict:
        cfg = self.db.config
        # Cache miss recovery from the supported Bot API method, not MTProto.
        obj = update.business_message or update.edited_business_message or update.deleted_business_messages
        connection_id = obj.business_connection_id if obj else None
        recovered = None
        if connection_id:
            async with self.db.sessions() as s:
                cached = await s.get(Connection, connection_id)
            if not cached:
                recovered = await self.telegram.get_business_connection(connection_id)
        async with self.db.transaction() as s:
            # One owner row orders settings changes, connections and all ingest transactions.
            owner = await s.get(Owner, cfg.owner_telegram_id, with_for_update=True)
            if await s.get(UpdateReceipt, update.update_id):
                return {"duplicate": True}
            s.add(UpdateReceipt(update_id=update.update_id))
            settings = OwnerSettings(**owner.settings)
            if update.business_connection:
                await save_connection(s, update.business_connection, owner.id, update.update_id)
            if recovered:
                await save_connection(s, recovered, owner.id)
                await s.flush()
            if connection_id:
                conn = await s.get(Connection, connection_id)
                if not conn or conn.owner_id != owner.id:
                    return {"ignored": "unauthorized_or_disabled_connection"}
                if update.deleted_business_messages:
                    # Disconnect blocks new ingestion/sends, not delayed privacy events.
                    await self.deleted(s, owner, update.deleted_business_messages)
                elif not conn.enabled:
                    return {"ignored": "unauthorized_or_disabled_connection"}
                else:
                    await self.message(
                        s, owner, settings, obj, update.update_id, edited=bool(update.edited_business_message)
                    )
        try:
            await self.redis.lpush("jobs:wake", "1")
            await self.redis.ltrim("jobs:wake", 0, 99)
        except Exception:
            pass  # PostgreSQL is the durable queue; worker also polls it.
        return {"accepted": True}

    async def message(self, s, owner, settings, m, update_id, edited=False):
        date, edit_date = timestamp(m.date), timestamp(m.edit_date)
        if m.chat.type != "private" or m.chat.id <= 0 or m.chat.id == owner.id or m.message_id <= 0:
            return
        cv = await s.scalar(
            select(Conversation)
            .where(
                Conversation.owner_id == owner.id,
                Conversation.connection_id == m.business_connection_id,
                Conversation.contact_id == m.chat.id,
            )
            .with_for_update()
        )
        if not cv:
            cv = Conversation(
                owner_id=owner.id,
                connection_id=m.business_connection_id,
                contact_id=m.chat.id,
                name=(m.chat.full_name or "")[:300],
            )
            s.add(cv)
            await s.flush()
        row = await s.scalar(
            select(Message).where(Message.conversation_id == cv.id, Message.telegram_id == m.message_id)
        )
        if not row and cv.indicator_started_at and not cv.indicator_message_id:
            from app.indicator import THINKING_DUCK_ID

            bot_id = int(self.db.config.bot_token.get_secret_value().split(":", 1)[0])
            if (
                m.from_user
                and m.from_user.id == owner.id
                and m.sender_business_bot
                and m.sender_business_bot.id == bot_id
                and m.sticker
                and m.sticker.file_unique_id == THINKING_DUCK_ID
                and not m.text
                and not m.caption
                and cv.indicator_started_at - timedelta(seconds=1)
                <= date
                <= cv.indicator_started_at + timedelta(seconds=30)
            ):
                # A trusted Telegram echo can resolve the lost ACK of our one
                # pending sticker. Never infer ownership from sticker identity alone.
                cv.indicator_message_id = m.message_id
                s.add(
                    Message(
                        conversation_id=cv.id,
                        telegram_id=m.message_id,
                        sender_id=owner.id,
                        direction="outgoing",
                        automation="automatic",
                        text="",
                        kind="reply_indicator",
                        source="reply_indicator",
                        sent_at=date,
                        last_update_id=update_id,
                    )
                )
                return
        if row:
            if row.deleted:
                return
            if row.last_update_id >= update_id and (
                not edited or not edit_date or (row.edited_at and edit_date <= row.edited_at)
            ):
                return
        if row and row.source == "reply_indicator":
            return  # Transient animation is not conversation content and must not invalidate generation.
        if row and row.source == "send_result" and (not edited or row.text == (m.text or m.caption or "")):
            return
        if row and not edited and row.source != "desktop_import":
            return
        if row and row.edited_at and (not edit_date or edit_date < row.edited_at):
            return
        direction, automation = classify(m, owner.id)
        text = m.text or m.caption or ""
        kind = m.content_type.value
        if not row:
            row = Message(conversation_id=cv.id, telegram_id=m.message_id, direction=direction, sent_at=date)
            s.add(row)
        row.sender_id = m.from_user.id if m.from_user else None
        row.direction, row.automation, row.text, row.kind = direction, automation, text, kind
        row.sent_at, row.edited_at, row.last_update_id = date, edit_date, update_id
        row.source = "business_update"
        cv.revision += 1
        cv.activity_at = max(cv.activity_at, date)
        await s.execute(delete(Summary).where(Summary.conversation_id == cv.id))
        await s.execute(delete(Fact).where(Fact.message_id == row.id))
        if direction == "outgoing" and automation == "manual_observed":
            cv.paused_until = now() + timedelta(seconds=settings.manual_pause_seconds)
        if direction == "incoming":
            # An edit may arrive before the original update. Its original date,
            # never edit_date, establishes the incoming-message reply window.
            cv.last_incoming = max(cv.last_incoming, date) if cv.last_incoming else date
        if direction == "incoming" and text:
            delay = random.uniform(settings.delay_min, settings.delay_max)
            s.add(
                Job(
                    conversation_id=cv.id,
                    revision=cv.revision,
                    settings_revision=owner.settings_revision,
                    due_at=now() + timedelta(seconds=delay),
                )
            )

    async def deleted(self, s, owner, obj):
        cv = await s.scalar(
            select(Conversation)
            .where(
                Conversation.owner_id == owner.id,
                Conversation.connection_id == obj.business_connection_id,
                Conversation.contact_id == obj.chat.id,
            )
            .with_for_update()
        )
        if not cv:
            cv = Conversation(
                owner_id=owner.id, connection_id=obj.business_connection_id, contact_id=obj.chat.id, name=""
            )
            s.add(cv)
            await s.flush()
        content_changed = False
        for mid in obj.message_ids:
            row = await s.scalar(
                select(Message).where(Message.conversation_id == cv.id, Message.telegram_id == mid)
            )
            if not row:
                row = Message(conversation_id=cv.id, telegram_id=mid, direction="unknown", sent_at=now())
                s.add(row)
            row.deleted, row.text = True, ""
            if row.source == "reply_indicator":
                if cv.indicator_message_id == mid:
                    cv.indicator_message_id, cv.indicator_started_at = None, None
                continue  # Indicator deletion/echo is cosmetic and must not cancel a newer generation.
            content_changed = True
            if row.id:
                await s.execute(delete(Fact).where(Fact.message_id == row.id))
        if content_changed:
            cv.revision += 1
            await s.execute(delete(Summary).where(Summary.conversation_id == cv.id))

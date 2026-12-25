import asyncio
import logging
from contextlib import asynccontextmanager

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from sqlalchemy import select

from app.events import timestamp
from app.models import Connection, Conversation, Job, Message, Owner, now
from app.policy import eligible
from app.schemas import OwnerSettings

log = logging.getLogger(__name__)
# Exact thinking duck from https://t.me/addstickers/UtyaDuck, verified visually.
STICKER_SET = "UtyaDuck"
THINKING_DUCK_ID = "AgADAgEAAladvQo"


class ReplyIndicator:
    def __init__(self, db, telegram):
        self.db, self.telegram = db, telegram
        self.sticker_id = None
        self.sticker_lock = asyncio.Lock()

    async def thinking_duck(self):
        # file_id belongs to the current bot; resolve the stable unique ID once per worker.
        async with self.sticker_lock:
            if self.sticker_id:
                return self.sticker_id
            async with asyncio.timeout(20):
                stickers = await self.telegram.get_sticker_set(STICKER_SET)
            self.sticker_id = next(
                (
                    s.file_id
                    for s in stickers.stickers
                    if s.file_unique_id == THINKING_DUCK_ID and s.is_animated
                ),
                None,
            )
            return self.sticker_id

    async def owned_message(self, s, cv, exclude_job_id=None):
        """A completed or possibly delivered reply can NEVER be reused/deleted as a placeholder."""
        mid = cv.indicator_message_id
        if not mid:
            return None
        row = await s.scalar(
            select(Message).where(
                Message.conversation_id == cv.id,
                Message.telegram_id == mid,
            )
        )
        query = select(Job.id).where(
            Job.conversation_id == cv.id,
            Job.telegram_message_id == mid,
            Job.state.in_(["sending", "sent", "unknown", "acknowledged"]),
        )
        if exclude_job_id:
            query = query.where(Job.id != exclude_job_id)
        attempted_reply = await s.scalar(query.limit(1))
        if (
            not row
            or row.deleted
            or row.source != "reply_indicator"
            or row.kind != "reply_indicator"
            or attempted_reply
        ):
            cv.indicator_message_id, cv.indicator_started_at = None, None
            return None
        return row

    async def locked_state(self, s, cid, jid=None, token=None):
        owner = await s.get(Owner, self.db.config.owner_telegram_id, with_for_update=True)
        cv = await s.get(Conversation, cid, with_for_update=True)
        if not cv or cv.owner_id != owner.id:
            return None
        settings = OwnerSettings(**owner.settings)
        conn = await s.get(Connection, cv.connection_id)
        if jid:
            job = await s.get(Job, jid, with_for_update=True)
            if not job or job.state != "generating" or job.lease_token != token:
                return None
            if eligible(owner, cv, conn, settings, job):
                return None
        if not settings.enabled or settings.mode != "auto" or not settings.progress_indicator:
            return None
        return owner, cv, settings

    async def start(self, cid, jid, token):
        async with self.db.transaction() as s:
            state = await self.locked_state(s, cid, jid, token)
            if not state:
                return
            _, cv, _ = state
            await self.owned_message(s, cv, exclude_job_id=jid)
            if cv.indicator_message_id or cv.indicator_started_at:
                return  # Reuse the same message; never retry a send whose ACK may have been lost.
            try:
                sticker = await self.thinking_duck()
            except (TelegramAPIError, OSError, TimeoutError):
                log.warning("indicator_sticker_unavailable conversation_id=%s", cid)
                return
            if not sticker:
                return
            cv.indicator_started_at = now()
        async with self.db.transaction() as s:
            state = await self.locked_state(s, cid, jid, token)
            if not state:
                cv = await s.get(Conversation, cid)
                if cv and not cv.indicator_message_id:
                    cv.indicator_started_at = None
                return
            owner, cv, _ = state
            try:
                async with asyncio.timeout(20):
                    sent = await self.telegram.send_sticker(
                        chat_id=cv.contact_id,
                        sticker=sticker,
                        business_connection_id=cv.connection_id,
                        disable_notification=True,
                        protect_content=True,
                    )
            except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter):
                cv.indicator_started_at = None  # Explicit refusal; no message was delivered.
                return
            except (TelegramAPIError, OSError, TimeoutError):
                log.warning("indicator_delivery_unconfirmed conversation_id=%s", cid)
                return
            if not sent.message_id:
                return
            cv.indicator_message_id = sent.message_id
            s.add(
                Message(
                    conversation_id=cid,
                    telegram_id=sent.message_id,
                    sender_id=owner.id,
                    direction="outgoing",
                    automation="automatic",
                    text="",
                    kind="reply_indicator",
                    source="reply_indicator",
                    sent_at=timestamp(sent.date),
                )
            )

    async def animate(self, cid, jid, token, stopped):
        # Telegram animates the sticker locally; only refresh the optional typing status.
        while not stopped.is_set():
            try:
                await asyncio.wait_for(stopped.wait(), timeout=3)
                break
            except TimeoutError:
                pass
            async with self.db.transaction() as s:
                state = await self.locked_state(s, cid, jid, token)
                if not state:
                    return
                _, cv, settings = state
                try:
                    async with asyncio.timeout(20):
                        if settings.typing:
                            await self.telegram.send_chat_action(
                                chat_id=cv.contact_id,
                                action="typing",
                                business_connection_id=cv.connection_id,
                            )
                except (TelegramAPIError, OSError, TimeoutError):
                    return  # Cosmetic animation failure must not fail the actual reply.

    @asynccontextmanager
    async def activity(self, cid, jid, token):
        await self.start(cid, jid, token)
        stopped = asyncio.Event()
        task = asyncio.create_task(self.animate(cid, jid, token, stopped))
        try:
            yield
        finally:
            # Stop the typing activity before sending the final answer.
            stopped.set()
            try:
                await task
            except Exception as e:
                log.warning("indicator_animation_failed error_type=%s", type(e).__name__)

    async def cleanup(self, cid):
        async with self.db.transaction() as s:
            owner = await s.get(Owner, self.db.config.owner_telegram_id, with_for_update=True)
            cv = await s.get(Conversation, cid, with_for_update=True)
            if not cv or cv.owner_id != owner.id or not cv.indicator_message_id:
                return
            current = await s.scalar(
                select(Job).where(
                    Job.conversation_id == cid,
                    Job.revision == cv.revision,
                    Job.state.in_(["pending", "ready", "generating", "sending", "unknown"]),
                )
            )
            if current:
                if current.state == "sending":
                    return
            row = await self.owned_message(s, cv)
            if not row:
                return
            if current and current.state != "unknown":
                conn = await s.get(Connection, cv.connection_id)
                if not eligible(owner, cv, conn, OwnerSettings(**owner.settings), current):
                    return  # Keep one indicator across cancellations/retries for the current input.
            try:
                async with asyncio.timeout(20):
                    await self.telegram.delete_business_messages(
                        business_connection_id=cv.connection_id,
                        message_ids=[cv.indicator_message_id],
                    )
            except TelegramBadRequest as e:
                if "not found" not in e.message.lower():
                    return
            except (TelegramAPIError, OSError, TimeoutError):
                return
            row.deleted = True
            cv.indicator_message_id, cv.indicator_started_at = None, None

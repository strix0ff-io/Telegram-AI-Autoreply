import asyncio
import logging
from contextlib import AsyncExitStack, suppress
from datetime import timedelta

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from redis.asyncio import Redis
from sqlalchemy import delete, select, update

from app.config import get_config
from app.context import ContextEngine, ContextOverflow
from app.db import Database
from app.events import timestamp
from app.i18n import state_text, tr
from app.indicator import ReplyIndicator
from app.llm import LLMError, Provider
from app.locks import lease
from app.models import Connection, Conversation, Job, Message, Owner, UpdateReceipt, now, uid
from app.policy import eligible
from app.reply import contains_internal_record, format_reply, strip_ai_signature, strip_model_reasoning
from app.schemas import OwnerSettings
from app.telegram import create_bot

log = logging.getLogger(__name__)


class StaleGeneration(Exception):
    def __init__(self, reason):
        self.reason = reason


class Worker:
    def __init__(self, db, redis, telegram, provider_factory=Provider):
        self.db, self.redis, self.telegram = db, redis, telegram
        self.provider_factory = provider_factory
        self.indicator = ReplyIndicator(db, telegram)

    async def recover(self):
        async with self.db.transaction() as s:
            expired = (
                await s.scalars(
                    select(Job).where(
                        Job.state == "sending",
                        Job.lease_until < now(),
                        Job.telegram_message_id.is_not(None),
                    )
                )
            ).all()
            for job in expired:
                cv = await s.get(Conversation, job.conversation_id, with_for_update=True)
                if cv and cv.indicator_message_id == job.telegram_message_id:
                    # The final edit may already have succeeded. Never overwrite it with another answer.
                    cv.indicator_message_id, cv.indicator_started_at = None, None
            # No automatic retry across an ambiguous send boundary.
            await s.execute(
                update(Job)
                .where(Job.state == "sending", Job.lease_until < now())
                .values(state="unknown", error="send_result_unknown", updated_at=now())
            )
            await s.execute(
                update(Job)
                .where(Job.state == "generating", Job.lease_until < now())
                .values(state="pending", lease_token=None, due_at=now(), updated_at=now())
            )

    async def claim(self) -> str | None:
        async with self.db.transaction() as s:
            await s.execute(
                update(Job)
                .where(
                    Job.state.in_(["pending", "ready"]),
                    Job.conversation_id == Conversation.id,
                    Conversation.owner_id == Owner.id,
                    (Job.revision != Conversation.revision)
                    | (Job.settings_revision != Owner.settings_revision),
                )
                .values(state="cancelled", error="superseded", updated_at=now())
            )
            job = await s.scalar(
                select(Job)
                .where(Job.state.in_(["pending", "ready"]), Job.due_at <= now())
                .order_by(Job.due_at)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if not job:
                return None
            job.state, job.lease_token = "generating", uid()
            job.lease_until = now() + timedelta(seconds=480)
            job.updated_at = now()
            return job.id

    async def defer(self, jid, token, seconds, error="", terminal=False):
        async with self.db.transaction() as s:
            await s.execute(
                update(Job)
                .where(Job.id == jid, Job.lease_token == token, Job.state == "generating")
                .values(
                    state="failed" if terminal else "pending",
                    error=error,
                    due_at=now() + timedelta(seconds=seconds),
                    updated_at=now(),
                    lease_token=None,
                )
            )

    async def process(self, jid):
        async with self.db.sessions() as s:
            original = await s.get(Job, jid)
            if not original:
                return
            cid, token = original.conversation_id, original.lease_token
        async with lease(self.redis, f"chat:{cid}") as acquired:
            if not acquired:
                await self.defer(jid, token, 2)
                return
            try:
                await self.run_job(jid, cid, token)
            except StaleGeneration as e:
                async with self.db.transaction() as s:
                    await s.execute(
                        update(Job)
                        .where(
                            Job.id == jid,
                            Job.lease_token == token,
                            Job.state == "generating",
                        )
                        .values(state="cancelled", error=e.reason, updated_at=now(), lease_token=None)
                    )
            except asyncio.CancelledError:
                await self.defer(jid, token, 0, "generation_interrupted")
                raise
            except LLMError as e:
                async with self.db.sessions() as s:
                    job = await s.get(Job, jid)
                    attempts = job.attempts if job else 3
                await self.defer(
                    jid, token, min(60, 2**attempts), e.code, terminal=not e.retryable or attempts >= 3
                )
            except ContextOverflow as e:
                await self.defer(jid, token, 0, str(e), terminal=True)
            except Exception as e:
                log.error("job_failed job_id=%s error_type=%s", jid, type(e).__name__)
                await self.defer(jid, token, 0, "internal_processing_error", terminal=True)
                await self.mark_send_unknown(jid, cid, token)
            finally:
                await self.indicator.cleanup(cid)

    async def mark_send_unknown(self, jid, cid, token):
        # The network edit may have succeeded even if persisting its ACK failed.
        async with self.db.transaction() as s:
            await s.get(Owner, self.db.config.owner_telegram_id, with_for_update=True)
            cv = await s.get(Conversation, cid, with_for_update=True)
            job = await s.get(Job, jid, with_for_update=True)
            if job and job.state == "sending" and job.lease_token == token:
                job.state, job.error, job.updated_at = "unknown", "send_result_unknown", now()
                if cv and cv.indicator_message_id == job.telegram_message_id:
                    cv.indicator_message_id, cv.indicator_started_at = None, None

    async def generate_current(self, provider, messages, jid, cid, token):
        """Close the HTTP request promptly when the input/settings change, freeing the LLM slot."""
        task = asyncio.create_task(provider.generate(messages))
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=0.4)
                async with self.db.sessions() as s:
                    owner = await s.get(Owner, self.db.config.owner_telegram_id)
                    cv = await s.get(Conversation, cid)
                    job = await s.get(Job, jid)
                    if not cv or not job or job.lease_token != token or job.state != "generating":
                        raise StaleGeneration("superseded")
                    conn = await s.get(Connection, cv.connection_id)
                    if reason := eligible(owner, cv, conn, OwnerSettings(**owner.settings), job):
                        raise StaleGeneration(reason)
                if done:
                    return task.result()
        finally:
            if not task.done():
                task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task

    async def run_job(self, jid, cid, token):
        async with self.db.transaction() as s:
            owner = await s.get(Owner, self.db.config.owner_telegram_id, with_for_update=True)
            cv = await s.get(Conversation, cid, with_for_update=True)
            job = await s.get(Job, jid, with_for_update=True)
            if not job or job.lease_token != token or job.state != "generating":
                return
            settings = OwnerSettings(**owner.settings)
            conn = await s.get(Connection, cv.connection_id)
            if reason := eligible(owner, cv, conn, settings, job):
                job.state, job.error = "cancelled", reason
                return
            latest = await s.scalar(
                select(Message)
                .where(
                    Message.conversation_id == cid,
                    Message.deleted.is_(False),
                    Message.kind != "reply_indicator",
                )
                .order_by(Message.sent_at.desc(), Message.telegram_id.desc())
                .limit(1)
            )
            if not latest or latest.direction != "incoming" or not latest.text:
                job.state, job.error = "cancelled", "no_latest_human_input"
                return
            if cv.last_sent and cv.last_sent + timedelta(seconds=settings.rate_seconds) > now():
                job.state, job.due_at = "pending", cv.last_sent + timedelta(seconds=settings.rate_seconds)
                return
            output = job.output
            key = self.db.decrypt(owner.encrypted_llm_key)
            messages = None if output else await ContextEngine().build(s, cv, settings)
        if not output:
            async with AsyncExitStack() as stack:
                slot = False
                for index in range(self.db.config.llm_parallelism):
                    if await stack.enter_async_context(lease(self.redis, f"llm:slot:{index}")):
                        slot = True
                        break
                if not slot:
                    await self.defer(jid, token, 2, "llm_busy")
                    return
                async with self.db.transaction() as s:
                    job = await s.get(Job, jid, with_for_update=True)
                    if not job or job.lease_token != token or job.state != "generating":
                        return
                    # Only an actual provider attempt spends the retry budget.
                    # Contention for a shared LLM slot is normal queue waiting.
                    job.attempts += 1
                provider = self.provider_factory(self.db.config, settings, key)
                async with self.indicator.activity(cid, jid, token):
                    output = await self.generate_current(provider, messages, jid, cid, token)
        else:
            # Old approval drafts were saved with their label/signature already attached.
            if settings.ai_label:
                output = output.removeprefix(settings.ai_label + "\n")
        output = strip_model_reasoning(strip_ai_signature(output))
        if not output:
            raise LLMError("provider_empty_or_oversize_completion")
        output = format_reply(
            output, settings.model, settings.ai_signature, settings.ai_label, language=settings.language
        )
        # Single Telegram message: no partially successful multi-part sends.
        if len(output.encode("utf-16-le")) // 2 > 4096:
            raise LLMError("reply_exceeds_telegram_limit")
        if contains_internal_record(output):
            raise LLMError("provider_internal_record")
        async with self.db.transaction() as s:
            owner = await s.get(Owner, self.db.config.owner_telegram_id, with_for_update=True)
            cv = await s.get(Conversation, cid, with_for_update=True)
            job = await s.get(Job, jid, with_for_update=True)
            if not job or job.lease_token != token or job.state != "generating":
                return
            current = OwnerSettings(**owner.settings)
            conn = await s.get(Connection, cv.connection_id)
            if reason := eligible(owner, cv, conn, current, job):
                job.state, job.error = "cancelled", reason
                return
            job.output, job.updated_at = output, now()
            if current.mode == "dry_run":
                job.state = "dry_run"
                return
            if current.mode == "approval" and not job.approved:
                job.state = "awaiting_approval"
                return
        await self.send(jid, cid, token)

    async def send(self, jid, cid, token):
        # Persist intent BEFORE any network send. Crash from here => unknown, never automatic resend.
        async with self.db.transaction() as s:
            owner = await s.get(Owner, self.db.config.owner_telegram_id, with_for_update=True)
            cv = await s.get(Conversation, cid, with_for_update=True)
            job = await s.get(Job, jid, with_for_update=True)
            if not job or job.lease_token != token or job.state != "generating":
                return
            settings = OwnerSettings(**owner.settings)
            conn = await s.get(Connection, cv.connection_id)
            if reason := eligible(owner, cv, conn, settings, job):
                job.state, job.error = "cancelled", reason
                return
            if contains_internal_record(job.output):
                job.state, job.error = "failed", "provider_internal_record"
                return
            await self.indicator.owned_message(s, cv, exclude_job_id=jid)
            # A sticker cannot be edited into text. Its ID must never become the reply's ID.
            job.state, job.lease_until = "sending", now() + timedelta(seconds=120)
        async with self.db.transaction() as s:
            # These locks serialize the final check and send with disabling/settings/ingest.
            owner = await s.get(Owner, self.db.config.owner_telegram_id, with_for_update=True)
            cv = await s.get(Conversation, cid, with_for_update=True)
            job = await s.get(Job, jid, with_for_update=True)
            if not job or job.state != "sending" or job.lease_token != token:
                return
            settings = OwnerSettings(**owner.settings)
            conn = await s.get(Connection, cv.connection_id)
            if reason := eligible(owner, cv, conn, settings, job):
                job.state, job.error = "cancelled", reason
                return
            await self.indicator.owned_message(s, cv, exclude_job_id=jid)
            try:
                live = await self.telegram.get_business_connection(cv.connection_id)
                if (
                    live.user.id != owner.id
                    or not live.is_enabled
                    or not live.rights
                    or not live.rights.can_reply
                ):
                    conn.enabled, conn.can_reply = live.is_enabled, False
                    job.state, job.error = "cancelled", "live_permission_revoked"
                    return
            except TelegramAPIError:
                job.state, job.error = "failed", "connection_check_failed"
                return
            if settings.typing:
                with suppress(TelegramAPIError):
                    await self.telegram.send_chat_action(
                        chat_id=cv.contact_id, action="typing", business_connection_id=cv.connection_id
                    )
            try:
                sent = await self.telegram.send_message(
                    chat_id=cv.contact_id,
                    text=job.output,
                    business_connection_id=cv.connection_id,
                    parse_mode=None,
                    protect_content=True,
                )
            except TelegramRetryAfter as e:
                job.attempts += 1
                job.state = "ready" if job.attempts < 5 else "failed"
                job.due_at = now() + timedelta(seconds=e.retry_after + 1)
                job.error = "telegram_flood_wait"
                return
            except (TelegramBadRequest, TelegramForbiddenError):
                job.state, job.error = "failed", "telegram_send_rejected"
                return
            except (TelegramAPIError, TelegramNetworkError, OSError, TimeoutError):
                job.state, job.error = "unknown", "send_result_unknown"
                return
            if not sent.message_id:
                job.state, job.error = "unknown", "send_result_missing_id"
                return
            job.state, job.telegram_message_id, job.updated_at = "sent", sent.message_id, now()
            cv.last_sent = now()
            # cleanup removes only the separate waiting sticker, after persisting the answer.
            # Lock prevents ingestion of the send echo until send_result is recorded.
            existing = await s.scalar(
                select(Message).where(
                    Message.conversation_id == cv.id, Message.telegram_id == sent.message_id
                )
            )
            if existing and existing.source == "reply_indicator":
                existing.text, existing.kind, existing.source = job.output, "text", "send_result"
                existing.edited_at = timestamp(sent.edit_date) or now()
            elif not existing:
                s.add(
                    Message(
                        conversation_id=cv.id,
                        telegram_id=sent.message_id,
                        sender_id=owner.id,
                        direction="outgoing",
                        automation="automatic",
                        text=job.output,
                        kind="text",
                        source="send_result",
                        sent_at=timestamp(sent.date),
                    )
                )

    async def notifications(self):
        async with self.db.transaction() as s:
            owner = await s.get(Owner, self.db.config.owner_telegram_id)
            settings = OwnerSettings(**owner.settings)
            states = ["awaiting_approval", "unknown"]
            if settings.error_policy == "notify_owner":
                states.append("failed")
            jobs = (
                await s.scalars(
                    select(Job)
                    .where(Job.state.in_(states), Job.notified.is_(False))
                    .with_for_update(skip_locked=True)
                    .limit(5)
                )
            ).all()
            for job in jobs:
                # Administrative notification may be lost on crash; drafts remain in menu.
                job.notified = True
                markup = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=tr("open_reply", language=settings.language),
                                callback_data=f"draft:{job.id}",
                            ),
                        ]
                    ]
                )
                with suppress(TelegramAPIError):
                    await self.telegram.send_message(
                        self.db.config.owner_telegram_id,
                        tr(
                            "notification",
                            language=settings.language,
                            id=job.id,
                            state=state_text(job.state, language=settings.language),
                        ),
                        reply_markup=markup,
                    )

    async def retention(self):
        async with self.db.transaction() as s:
            owner = await s.get(Owner, self.db.config.owner_telegram_id, with_for_update=True)
            days = OwnerSettings(**owner.settings).retention_days
            if days:
                cutoff = now() - timedelta(days=days)
                conversations = select(Conversation.id).where(Conversation.owner_id == owner.id)
                affected = select(Message.conversation_id).where(Message.sent_at < cutoff)
                await s.execute(
                    update(Conversation)
                    .where(Conversation.owner_id == owner.id, Conversation.id.in_(affected))
                    .values(revision=Conversation.revision + 1)
                )
                await s.execute(
                    delete(Message).where(
                        Message.sent_at < cutoff, Message.conversation_id.in_(conversations)
                    )
                )
                await s.execute(
                    delete(Job).where(
                        Job.updated_at < cutoff,
                        Job.conversation_id.in_(conversations),
                        Job.state.not_in(["pending", "ready", "generating", "sending"]),
                    )
                )
                from app.models import Summary

                await s.execute(delete(Summary).where(Summary.conversation_id.in_(conversations)))
            # Receipts are small; 30d exceeds Telegram's update retention.
            await s.execute(
                delete(UpdateReceipt).where(UpdateReceipt.received_at < now() - timedelta(days=30))
            )

    async def loop(self):
        tick = 0
        running = set()

        def completed(task):
            running.discard(task)
            if not task.cancelled() and (error := task.exception()) is not None:
                # Errors before process()'s handler (for example Redis lease
                # acquisition) must not reach asyncio's raw traceback logger.
                log.error("worker_task_failed error_type=%s", type(error).__name__)

        try:
            while True:
                try:
                    await self.redis.set("health:worker", str(now().timestamp()), ex=30)
                    await self.recover()
                    while len(running) < self.db.config.worker_concurrency:
                        jid = await self.claim()
                        if not jid:
                            break
                        task = asyncio.create_task(self.process(jid))
                        running.add(task)
                        task.add_done_callback(completed)
                    if tick % 5 == 0:
                        await self.notifications()
                        async with self.db.sessions() as s:
                            indicators = (
                                await s.scalars(
                                    select(Conversation.id).where(
                                        Conversation.indicator_message_id.is_not(None),
                                        Conversation.owner_id == self.db.config.owner_telegram_id,
                                    )
                                )
                            ).all()
                        for cid in indicators:
                            await self.indicator.cleanup(cid)
                    if tick % 3600 == 0:
                        await self.retention()
                    tick += 1
                    await self.redis.blpop("jobs:wake", timeout=1)
                except Exception as e:
                    log.error("worker_loop_error error_type=%s", type(e).__name__)
                    await asyncio.sleep(2)
        finally:
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)


async def main():
    from app.logging import setup_logging

    cfg = get_config()
    setup_logging(cfg.log_level)
    db, redis = Database(cfg), Redis.from_url(cfg.redis_url)
    bot = create_bot(cfg)
    try:
        await Worker(db, redis, bot).loop()
    finally:
        await bot.session.close()
        await redis.aclose()
        await db.engine.dispose()


if __name__ == "__main__":
    from app.runtime import run_service

    run_service(main())

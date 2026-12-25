import asyncio
import logging

from aiogram import Dispatcher
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.utils.serialization import deserialize_telegram_object_to_python
from redis.asyncio import Redis

from app.client import Backend, BackendError
from app.config import get_config
from app.locks import lease
from app.logging import setup_logging
from app.telegram import create_bot
from app.ui import create_router

ALLOWED_UPDATES = [
    "message",
    "callback_query",
    "business_connection",
    "business_message",
    "edited_business_message",
    "deleted_business_messages",
]
log = logging.getLogger(__name__)


async def poll_updates(redis, backend, bot, dispatcher):
    while True:
        update_id = None
        try:
            await redis.set("health:bot", "1", ex=45)
            offset = (await backend.call("GET", "/telegram/cursor"))["offset"]
            updates = await bot.get_updates(offset=offset, timeout=20, allowed_updates=ALLOWED_UPDATES)
            for update in updates:
                update_id = update.update_id
                if any(
                    (
                        update.business_connection,
                        update.business_message,
                        update.edited_business_message,
                        update.deleted_business_messages,
                    )
                ):
                    # aiogram's nested LinkPreviewOptions can contain Default sentinels.
                    # Its serializer removes those and preserves Telegram field aliases.
                    await backend.call(
                        "POST",
                        "/telegram/updates",
                        json=deserialize_telegram_object_to_python(update),
                    )
                elif update.message or update.callback_query:
                    await dispatcher.feed_update(bot, update)
                next_offset = update.update_id + 1
                await backend.call("PUT", "/telegram/cursor", json={"offset": next_offset})
                offset = next_offset
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
        except (BackendError, TelegramAPIError, OSError) as e:
            log.error("polling_retry error_type=%s", type(e).__name__)
            await asyncio.sleep(3)
        except Exception as e:
            # Do not ACK or skip a failed update; retry from the durable cursor.
            # Never log exception text or update content (they may contain private data).
            log.error("polling_update_failed update_id=%s error_type=%s", update_id, type(e).__name__)
            await asyncio.sleep(3)


async def main():
    cfg = get_config()
    setup_logging(cfg.log_level)
    redis = Redis.from_url(cfg.redis_url)
    backend, bot = Backend(cfg), create_bot(cfg)
    storage = RedisStorage(redis, state_ttl=3600, data_ttl=3600)
    dispatcher = Dispatcher(storage=storage)
    dispatcher.include_router(create_router(backend, cfg))
    try:
        async with lease(redis, "telegram:poller") as acquired:
            if not acquired:
                raise RuntimeError("Another polling process holds the lease")
            webhook = await bot.get_webhook_info()
            if webhook.url:
                raise RuntimeError("Webhook is configured; remove it explicitly before starting polling")
            await poll_updates(redis, backend, bot, dispatcher)
    finally:
        await dispatcher.storage.close()
        await backend.close()
        await bot.session.close()
        await redis.aclose()


if __name__ == "__main__":
    from app.runtime import run_service

    run_service(main())

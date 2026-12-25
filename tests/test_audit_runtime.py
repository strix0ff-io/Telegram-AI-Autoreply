import asyncio
import logging
import traceback
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import create_app
from app.config import Config
from app.db import Database
from app.logging import setup_logging
from app.models import Connection, Cursor, Message, Owner, UpdateReceipt, now


async def test_concurrent_bootstrap_preserves_single_owner(db, config, monkeypatch):
    async with db.transaction() as session:
        await session.execute(delete(Owner))
    replicas = [Database(config) for _ in range(6)]
    barrier = asyncio.Barrier(len(replicas))
    original_get = AsyncSession.get

    async def simultaneous_read(session, entity, ident, **kwargs):
        result = await original_get(session, entity, ident, **kwargs)
        if entity is Owner and result is None:
            await asyncio.wait_for(barrier.wait(), timeout=5)
        return result

    monkeypatch.setattr(AsyncSession, "get", simultaneous_read)
    try:
        await asyncio.gather(*(replica.bootstrap() for replica in replicas))
        async with db.sessions() as session:
            assert len((await session.scalars(select(Owner))).all()) == 1
    finally:
        await asyncio.gather(*(replica.engine.dispose() for replica in replicas))


def test_asgi_exception_log_does_not_disclose_private_content(caplog):
    setup_logging()
    logger = logging.getLogger("uvicorn.error")
    with caplog.at_level(logging.ERROR, logger="uvicorn.error"):
        try:
            raise ValueError("PRIVATE_DIALOGUE_SENTINEL")
        except ValueError:
            logger.error("Exception in ASGI application", exc_info=True)
    assert "PRIVATE_DIALOGUE_SENTINEL" not in caplog.text
    assert "ValueError" in caplog.text


def test_lifespan_preformatted_exception_is_redacted(caplog):
    setup_logging()
    with caplog.at_level(logging.ERROR, logger="uvicorn.error"):
        try:
            raise ValueError("PRIVATE_STARTUP_SENTINEL")
        except ValueError:
            logging.getLogger("uvicorn.error").error(traceback.format_exc())
    assert "PRIVATE_STARTUP_SENTINEL" not in caplog.text
    assert "startup_traceback_redacted" in caplog.text


async def test_update_id_epoch_reset_drops_only_expired_receipts(client, events, db):
    from aiogram.types import Update

    from tests.conftest import business_update, connection

    await events.ingest(Update(update_id=90000, business_connection=connection()))
    await client.put("/api/v1/telegram/cursor", json={"offset": 90001})
    async with db.transaction() as session:
        cursor = await session.get(Cursor, 1)
        cursor.updated_at = now() - timedelta(days=8)
        session.add(UpdateReceipt(update_id=42, received_at=now() - timedelta(days=8)))
        session.add(UpdateReceipt(update_id=43, received_at=now()))
    assert (await client.get("/api/v1/telegram/cursor")).json()["offset"] == 0
    result = await events.ingest(business_update(42, mid=10, text="NEW_EPOCH_MESSAGE"))
    assert result.get("accepted")
    assert (await events.ingest(business_update(42, mid=10))).get("duplicate")
    assert (await events.ingest(business_update(43, mid=11))).get("duplicate")
    await events.ingest(Update(update_id=44, business_connection=connection(can_reply=False)))
    async with db.sessions() as session:
        assert not (await session.get(Connection, "bc-1")).can_reply
        assert (await session.scalar(select(Message))).text == "NEW_EPOCH_MESSAGE"


async def test_api_startup_failure_closes_owned_resources(config, monkeypatch):
    database = SimpleNamespace(
        bootstrap=AsyncMock(side_effect=RuntimeError("synthetic failure")),
        engine=SimpleNamespace(dispose=AsyncMock()),
    )
    telegram = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))
    redis = SimpleNamespace(aclose=AsyncMock())
    monkeypatch.setattr("app.api.Database", lambda _: database)
    monkeypatch.setattr("app.api.create_bot", lambda _: telegram)
    monkeypatch.setattr("app.api.Redis.from_url", lambda _: redis)
    app = create_app(config)
    with pytest.raises(RuntimeError, match="synthetic failure"):
        async with app.router.lifespan_context(app):
            pass
    database.engine.dispose.assert_awaited_once()
    telegram.session.close.assert_awaited_once()
    redis.aclose.assert_awaited_once()


def test_invalid_config_does_not_echo_secret_input(config):
    values = config.model_dump() | {"internal_api_key": "PRIVATE_SHORT_KEY"}
    with pytest.raises(ValidationError) as error:
        Config(_env_file=None, **values)
    assert "PRIVATE_SHORT_KEY" not in str(error.value)


async def test_bootstrap_does_not_revalidate_unused_initial_defaults(db, config):
    replica = Database(config.model_copy(update={"llm_base_url": "unused-invalid-default"}))
    try:
        await replica.bootstrap()
        async with db.sessions() as session:
            assert (await session.get(Owner, config.owner_telegram_id)).settings[
                "base_url"
            ] == config.llm_base_url
    finally:
        await replica.engine.dispose()

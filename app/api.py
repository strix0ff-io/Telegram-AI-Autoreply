import json
import logging
import secrets
import tempfile
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Annotated

from aiogram.types import Update
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBasic, HTTPBasicCredentials, HTTPBearer
from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy import delete, func, select, text, update

from app.config import get_config
from app.context import SYSTEM, ContextEngine, ContextOverflow
from app.db import Database
from app.events import EventService
from app.importer import ImportErrorDetail, import_export
from app.llm import LLMError, Provider, origin, validate_endpoint
from app.models import (
    Connection,
    Conversation,
    Cursor,
    Fact,
    Job,
    Message,
    Owner,
    Summary,
    UpdateReceipt,
    now,
)
from app.schemas import (
    PRESETS,
    ConfirmInput,
    ContactSettings,
    CursorInput,
    FactInput,
    KeyInput,
    OwnerSettings,
    OwnerSettingsPatch,
    SettingsPatch,
    TelegramUpdateInput,
    TestInput,
)
from app.telegram import create_bot


def create_app(config=None, database=None, telegram=None, redis_client=None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        from app.logging import setup_logging

        setup_logging()  # Also redact failures while loading the configuration.
        cfg = config or get_config()
        setup_logging(cfg.log_level)
        app.state.config = cfg
        async with AsyncExitStack() as resources:
            app.state.db = database or Database(cfg)
            if database is None:
                resources.push_async_callback(app.state.db.engine.dispose)
            app.state.telegram = telegram or create_bot(cfg)
            if telegram is None:
                resources.push_async_callback(app.state.telegram.session.close)
            app.state.redis = redis_client or Redis.from_url(cfg.redis_url)
            if redis_client is None:
                resources.push_async_callback(app.state.redis.aclose)
            await app.state.db.bootstrap()
            yield

    app = FastAPI(
        title="Telegram-AI-Autoreply",
        version="1.0.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.exception_handler(Exception)
    async def sanitized_error(request, exc):
        logging.getLogger(__name__).error("api_error error_type=%s", type(exc).__name__)
        return JSONResponse({"detail": "internal_error"}, status_code=500)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return JSONResponse(
            {"detail": "invalid_request", "fields": [list(e["loc"]) for e in exc.errors()]}, status_code=422
        )

    bearer = HTTPBearer(auto_error=False)
    basic = HTTPBasic(auto_error=False)

    async def auth(
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
        login: Annotated[HTTPBasicCredentials | None, Depends(basic)],
    ):
        value = credentials.credentials if credentials else (login.password if login else "")
        if not secrets.compare_digest(
            value.encode(), request.app.state.config.internal_api_key.get_secret_value().encode()
        ):
            raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Basic"})

    @app.middleware("http")
    async def limit_body(request, call_next):
        maximum = (
            request.app.state.config.import_max_bytes if request.url.path.endswith("/import") else 1_000_000
        )
        length = request.headers.get("content-length")
        if length:
            try:
                if int(length) > maximum or int(length) < 0:
                    return JSONResponse({"detail": "body_too_large"}, 413)
            except ValueError:
                return JSONResponse({"detail": "invalid_length"}, 400)
        received = 0
        receive = request._receive

        async def bounded_receive():
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > maximum:
                raise HTTPException(413, "body_too_large")
            return message

        request._receive = bounded_receive
        return await call_next(request)

    @app.get("/live")
    async def live():
        return {"alive": True}

    @app.get("/docs", dependencies=[Depends(auth)], include_in_schema=False)
    async def docs():
        return get_swagger_ui_html(openapi_url="/openapi.json", title="Telegram-AI-Autoreply API")

    @app.get("/openapi.json", dependencies=[Depends(auth)], include_in_schema=False)
    async def openapi():
        return app.openapi()

    router = APIRouter(prefix="/api/v1", dependencies=[Depends(auth)])

    def db() -> Database:
        return app.state.db

    async def owner(s, lock=False):
        return await s.get(Owner, app.state.config.owner_telegram_id, with_for_update=lock)

    async def conversation(s, cid, lock=False):
        row = await s.get(Conversation, cid, with_for_update=lock)
        if not row or row.owner_id != app.state.config.owner_telegram_id:
            raise HTTPException(404, "conversation_not_found")
        return row

    async def provider():
        async with db().sessions() as s:
            row = await owner(s)
            return Provider(
                app.state.config, OwnerSettings(**row.settings), db().decrypt(row.encrypted_llm_key)
            )

    @router.get("/health")
    async def health():
        status = {}
        try:
            async with db().sessions() as s:
                await s.execute(text("SELECT 1"))
            status["postgres"] = True
        except Exception:
            status["postgres"] = False
        try:
            status["redis"] = bool(await app.state.redis.ping())
            status["bot"] = bool(await app.state.redis.get("health:bot"))
            status["worker"] = bool(await app.state.redis.get("health:worker"))
        except Exception:
            status.update(redis=False, bot=False, worker=False)
        return {"api": True, **status}

    @router.get("/settings")
    async def settings_get():
        async with db().sessions() as s:
            row = await owner(s)
            return {
                "values": OwnerSettings(**row.settings).model_dump(),
                "revision": row.settings_revision,
                "has_api_key": bool(row.encrypted_llm_key),
            }

    @router.patch("/settings")
    async def settings_patch(body: OwnerSettingsPatch):
        async with db().transaction() as s:
            row = await owner(s, True)
            if body.expected_revision is not None and body.expected_revision != row.settings_revision:
                raise HTTPException(409, "settings_changed")
            try:
                values = OwnerSettings(**row.settings).model_dump() | body.values
                if "owner_prompt" in body.values:
                    # An explicitly saved prompt belongs to the user, even if
                    # its text happens to match one of the built-in prompts.
                    values["owner_prompt_is_default"] = False
                settings = OwnerSettings(**values)
                validate_endpoint(settings.base_url, app.state.config)
            except (ValidationError, LLMError) as e:
                raise HTTPException(422, "invalid_settings_or_endpoint") from e
            if origin(settings.base_url) != origin(OwnerSettings(**row.settings).base_url):
                row.encrypted_llm_key = ""
            row.settings = settings.model_dump()
            row.settings_revision += 1
            return {"values": row.settings, "revision": row.settings_revision}

    @router.post("/settings/reset")
    async def reset_settings(body: ConfirmInput):
        if not body.confirm:
            raise HTTPException(409, "confirmation_required")
        async with db().transaction() as s:
            row = await owner(s, True)
            row.settings = OwnerSettings(
                language=OwnerSettings(**row.settings).language,
                provider=app.state.config.llm_provider,
                base_url=app.state.config.llm_base_url,
                model=app.state.config.llm_model,
            ).model_dump()
            row.encrypted_llm_key = ""
            row.settings_revision += 1
        return {"reset": True}

    @router.put("/providers/key")
    async def set_key(body: KeyInput):
        async with db().transaction() as s:
            row = await owner(s, True)
            row.encrypted_llm_key = db().encrypt(body.value)
            row.settings_revision += 1
        return {"has_api_key": bool(body.value)}

    @router.get("/providers")
    async def providers():
        return {"presets": PRESETS, "allowed_origins": app.state.config.llm_allowed_origins.split(",")}

    @router.get("/models")
    async def models():
        try:
            selected = await provider()
            return {
                "models": await selected.models(),
                "scope": {"provider": selected.settings.provider, "base_url": selected.settings.base_url},
            }
        except LLMError as e:
            raise HTTPException(503, e.code) from e

    @router.post("/generation/test")
    async def test_generation(body: TestInput):
        p = await provider()
        try:
            async with db().sessions() as s:
                row = await owner(s)
                settings = OwnerSettings(**row.settings)
            # Test has no contact context and cannot send Telegram messages.
            from app.context import cost

            prompt = SYSTEM + "\nИнструкции стиля:\n" + settings.owner_prompt
            if cost(prompt) + cost(body.text) + settings.max_output_tokens + 1024 > settings.context_window:
                raise HTTPException(422, "test_exceeds_context")
            from app.locks import lease

            async with lease(app.state.redis, "llm:slot:0") as acquired:
                if not acquired:
                    raise HTTPException(429, "llm_busy")
                answer = await p.generate(
                    [{"role": "system", "content": prompt}, {"role": "user", "content": body.text}]
                )
            return {"text": answer, "sent": False}
        except LLMError as e:
            raise HTTPException(503, e.code) from e

    @router.post("/telegram/updates")
    async def ingest(payload: TelegramUpdateInput):
        try:
            update = Update.model_validate(payload.model_dump(exclude_none=True))
        except ValidationError as e:
            raise HTTPException(422, "invalid_telegram_update") from e
        return await EventService(db(), app.state.telegram, app.state.redis).ingest(update)

    @router.get("/telegram/cursor")
    async def cursor_get():
        async with db().transaction() as s:
            current_owner = await owner(s, True)
            row = await s.get(Cursor, 1, with_for_update=True)
            # Telegram may choose a random (lower) update ID after a week without updates.
            cutoff = now() - timedelta(days=6)
            if row and row.updated_at <= cutoff:
                # Reset the ordering fence and expired receipts atomically. A
                # new epoch may reuse an old ID; current retry receipts survive.
                await s.execute(delete(UpdateReceipt).where(UpdateReceipt.received_at <= cutoff))
                await s.execute(
                    update(Connection)
                    .where(Connection.owner_id == current_owner.id)
                    .values(last_update_id=-1)
                )
                row.offset, row.updated_at = 0, now()
            return {"offset": row.offset if row else 0}

    @router.put("/telegram/cursor")
    async def cursor_put(body: CursorInput):
        value = body.offset
        async with db().transaction() as s:
            await owner(s, True)
            row = await s.get(Cursor, 1, with_for_update=True)
            if row:
                row.offset = value if row.updated_at <= now() - timedelta(days=6) else max(row.offset, value)
                row.updated_at = now()
            else:
                s.add(Cursor(id=1, offset=value))
        return {"saved": True}

    @router.get("/conversations")
    async def conversations(offset: int = 0, limit: int = 8):
        if offset < 0 or not 1 <= limit <= 50:
            raise HTTPException(422, "invalid_pagination")
        async with db().sessions() as s:
            rows = (
                await s.scalars(
                    select(Conversation)
                    .where(Conversation.owner_id == app.state.config.owner_telegram_id)
                    .order_by(Conversation.activity_at.desc(), Conversation.id)
                    .offset(offset)
                    .limit(limit + 1)
                )
            ).all()
            return {
                "items": [
                    {
                        "id": c.id,
                        "name": c.name,
                        "contact_id": c.contact_id,
                        "connection_id": c.connection_id,
                        "settings": ContactSettings(**c.settings).model_dump(),
                        "activity_at": c.activity_at,
                    }
                    for c in rows[:limit]
                ],
                "more": len(rows) > limit,
            }

    @router.get("/conversations/{cid}")
    async def get_conversation(cid: str):
        async with db().sessions() as s:
            cv = await conversation(s, cid)
            count = await s.scalar(
                select(func.count()).select_from(Message).where(Message.conversation_id == cid)
            )
            facts = (await s.scalars(select(Fact).where(Fact.conversation_id == cid).limit(30))).all()
            summary = await s.get(Summary, cid)
            return {
                "id": cv.id,
                "name": cv.name,
                "contact_id": cv.contact_id,
                "connection_id": cv.connection_id,
                "settings": ContactSettings(**cv.settings).model_dump(),
                "messages": count,
                "activity_at": cv.activity_at,
                "paused_until": cv.paused_until,
                "summary": summary.entries if summary and summary.revision == cv.revision else [],
                "facts": [
                    {
                        "id": f.id,
                        "speaker_id": f.speaker_id,
                        "quote": f.quote,
                        "source_message_id": f.message_id,
                    }
                    for f in facts
                ],
            }

    @router.patch("/conversations/{cid}")
    async def patch_conversation(cid: str, body: SettingsPatch):
        async with db().transaction() as s:
            await owner(s, True)
            cv = await conversation(s, cid, True)
            try:
                cv.settings = ContactSettings(**(cv.settings | body.values)).model_dump()
            except ValidationError as e:
                raise HTTPException(422, "invalid_contact_settings") from e
            cv.revision += 1
        return {"updated": True}

    @router.post("/conversations/{cid}/reset")
    async def reset_contact(cid: str, body: ConfirmInput):
        if not body.confirm:
            raise HTTPException(409, "confirmation_required")
        async with db().transaction() as s:
            await owner(s, True)
            cv = await conversation(s, cid, True)
            cv.settings = ContactSettings().model_dump()
            cv.paused_until = None
            cv.revision += 1
        return {"reset": True}

    @router.delete("/conversations/{cid}/history")
    async def clear_history(cid: str, body: ConfirmInput):
        if not body.confirm:
            raise HTTPException(409, "confirmation_required")
        async with db().transaction() as s:
            await owner(s, True)
            cv = await conversation(s, cid, True)
            await s.execute(delete(Summary).where(Summary.conversation_id == cid))
            await s.execute(delete(Message).where(Message.conversation_id == cid))
            await s.execute(delete(Job).where(Job.conversation_id == cid))
            cv.revision += 1
            cv.last_incoming = None
        return {"deleted": True}

    @router.get("/conversations/{cid}/export")
    async def export(cid: str):
        async with db().sessions() as s:
            await conversation(s, cid)

        async def stream():
            yield '{"format":"business-autoreply-v1","messages":['
            first = True
            async with db().sessions() as s:
                rows = await s.stream_scalars(
                    select(Message)
                    .where(Message.conversation_id == cid)
                    .order_by(Message.sent_at, Message.telegram_id)
                    .execution_options(yield_per=200)
                )
                async for m in rows:
                    data = {
                        k: getattr(m, k)
                        for k in (
                            "id",
                            "telegram_id",
                            "sender_id",
                            "direction",
                            "automation",
                            "text",
                            "kind",
                            "source",
                            "sent_at",
                            "edited_at",
                            "deleted",
                        )
                    }
                    yield ("" if first else ",") + json.dumps(jsonable_encoder(data), ensure_ascii=False)
                    first = False
            yield "]}"

        return StreamingResponse(
            stream(),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{cid}.json"'},
        )

    @router.post("/conversations/{cid}/import")
    async def import_history(cid: str, request: Request):
        async with db().sessions() as s:
            await conversation(s, cid)
        # A raw JSON body, not an unsafe server filesystem path or arbitrary URL.
        with tempfile.TemporaryDirectory(prefix="autoreply-import-") as folder:
            path = Path(folder) / "history.json"
            total = 0
            import aiofiles

            async with aiofiles.open(path, "wb") as f:
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > app.state.config.import_max_bytes:
                        raise HTTPException(413, "import_too_large")
                    await f.write(chunk)
            try:
                return await import_export(db(), path, cid)
            except ImportErrorDetail as e:
                raise HTTPException(422, str(e)) from e

    @router.get("/context/{cid}")
    async def context(cid: str):
        async with db().transaction() as s:
            row = await owner(s, True)
            cv = await conversation(s, cid, True)
            try:
                return {"messages": await ContextEngine().build(s, cv, OwnerSettings(**row.settings))}
            except ContextOverflow as e:
                raise HTTPException(422, str(e)) from e

    @router.post("/context/{cid}/facts")
    async def pin_fact(cid: str, body: FactInput):
        async with db().transaction() as s:
            await owner(s, True)
            cv = await conversation(s, cid, True)
            m = await s.get(Message, body.message_id)
            if (
                not m
                or m.conversation_id != cid
                or m.deleted
                or m.sender_id not in {cv.owner_id, cv.contact_id}
                or not m.text
            ):
                raise HTTPException(422, "invalid_source")
            if not await s.scalar(select(Fact).where(Fact.message_id == m.id)):
                s.add(Fact(conversation_id=cid, message_id=m.id, speaker_id=m.sender_id, quote=m.text))
            cv.revision += 1
        return {"pinned": True}

    @router.get("/jobs")
    async def jobs(offset: int = 0):
        if offset < 0:
            raise HTTPException(422, "invalid_offset")
        async with db().sessions() as s:
            rows = (
                await s.scalars(
                    select(Job)
                    .join(Conversation)
                    .where(
                        Conversation.owner_id == app.state.config.owner_telegram_id,
                        Job.state.in_(["awaiting_approval", "unknown", "failed", "dry_run"]),
                    )
                    .order_by(Job.updated_at.desc(), Job.id)
                    .offset(offset)
                    .limit(9)
                )
            ).all()
            return {"items": [{"id": j.id, "state": j.state} for j in rows[:8]], "more": len(rows) > 8}

    @router.get("/jobs/{jid}")
    async def get_job(jid: str):
        async with db().sessions() as s:
            j = await s.get(Job, jid)
            if not j:
                raise HTTPException(404, "job_not_found")
            cv = await conversation(s, j.conversation_id)
            return {
                "id": j.id,
                "state": j.state,
                "text": j.output,
                "error": j.error,
                "contact_id": cv.contact_id,
                "telegram_message_id": j.telegram_message_id,
            }

    @router.post("/jobs/{jid}/{action}")
    async def decide_job(jid: str, action: str, body: ConfirmInput):
        if action not in {"approve", "reject", "acknowledge"} or not body.confirm:
            raise HTTPException(422, "invalid_decision")
        async with db().transaction() as s:
            await owner(s, True)
            j = await s.get(Job, jid, with_for_update=True)
            if not j:
                raise HTTPException(404, "job_not_found")
            await conversation(s, j.conversation_id)
            if j.state == "unknown" and action == "acknowledge":
                j.state = "acknowledged"
            elif j.state == "awaiting_approval" and action in {"approve", "reject"}:
                j.approved = action == "approve"
                j.state = "ready" if j.approved else "cancelled"
                j.due_at = now()
            else:
                raise HTTPException(409, "job_state_changed")
        return {"updated": True}

    @router.get("/diagnostics")
    async def diagnostics():
        async with db().sessions() as s:
            row = await owner(s)
            connections = (await s.scalars(select(Connection).where(Connection.owner_id == row.id))).all()
            counts = (
                await s.execute(
                    select(Job.state, func.count())
                    .join(Conversation)
                    .where(Conversation.owner_id == row.id)
                    .group_by(Job.state)
                )
            ).all()
            error = await s.scalar(
                select(Job.error)
                .join(Conversation)
                .where(
                    Job.error != "",
                    Conversation.owner_id == row.id,
                )
                .order_by(Job.updated_at.desc())
                .limit(1)
            )
            last_sent = await s.scalar(
                select(func.max(Conversation.last_sent)).where(Conversation.owner_id == row.id)
            )
            conversations_count = await s.scalar(
                select(func.count()).select_from(Conversation).where(Conversation.owner_id == row.id)
            )
            settings = OwnerSettings(**row.settings)
            return {
                "connections": [
                    {"id": c.id, "enabled": c.enabled, "can_reply": c.can_reply, "updated_at": c.updated_at}
                    for c in connections
                ],
                "jobs": dict(counts),
                "last_error": error,
                "last_sent": last_sent,
                "conversations": conversations_count,
                "model": settings.model,
                "provider": settings.provider,
            }

    app.include_router(router)
    return app


app = create_app()

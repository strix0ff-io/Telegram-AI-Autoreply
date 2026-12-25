import json
import tempfile
import time
from pathlib import Path

from aiogram import BaseMiddleware, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app.client import BackendError
from app.i18n import CATALOGS, LANGUAGES, current_language, error_text, setting_text, state_text, tr
from app.schemas import PRESETS, OwnerSettings

GROUPS = {
    "auto": [
        "enabled",
        "mode",
        "access_mode",
        "delay_min",
        "delay_max",
        "manual_pause_seconds",
        "rate_seconds",
        "typing",
        "progress_indicator",
        "ai_label",
        "ai_signature",
        "error_policy",
    ],
    "ai": ["model", "temperature", "top_p", "max_output_tokens", "context_window", "timeout"],
    "prompt": ["owner_prompt", "owner_profile", "share_profile"],
    "memory": ["history_budget", "recent_messages", "summaries", "long_term_memory"],
    "extra": ["retention_days"],
}
CHOICES = {
    "mode": ["approval", "auto", "dry_run"],
    "access_mode": ["whitelist", "all"],
    "error_policy": ["silent", "notify_owner"],
}


def keyboard(rows):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=data) for label, data in row] for row in rows
        ]
    )


def compact(value, maximum=50, field=""):
    if isinstance(value, bool):
        return tr("yes") if value else tr("no")
    return setting_text(field, value).replace("\n", " ")[:maximum] or "—"


def localized_report(value):
    """Translate report labels and statuses; retain IDs, dates and model names."""

    def translate(item, parent=""):
        if isinstance(item, dict):
            result = {}
            for key, child in item.items():
                label = (
                    state_text(key)
                    if parent == "jobs"
                    else (tr("report." + key) if "report." + key in CATALOGS["en"] else key)
                )
                result[label] = translate(child, key)
            return result
        if isinstance(item, list):
            return [translate(child, parent) for child in item]
        if isinstance(item, bool):
            return tr("yes" if item else "no")
        if parent in {"last_error", "llm"} and item:
            return error_text(item)
        return item if item is not None else "—"

    return json.dumps(translate(value), ensure_ascii=False, indent=2)


class Input(StatesGroup):
    value = State()
    document = State()


class OwnerOnly(BaseMiddleware):
    def __init__(self, owner_id, backend):
        self.owner_id = owner_id
        self.backend = backend
        self.language = "en"

    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        message = event.message if isinstance(event, CallbackQuery) else event
        if (
            not user
            or user.id != self.owner_id
            or not message
            or message.chat.type != "private"
            or message.chat.id != self.owner_id
        ):
            if isinstance(event, CallbackQuery):
                await event.answer(tr("error.access_denied", language="en"), show_alert=True)
            return None
        try:
            values = (await self.backend.call("GET", "/settings"))["values"]
            self.language = values.get("language", "en")
        except BackendError:
            # Keep the last known locale for an API outage. It is never kept in
            # expiring FSM data; the database remains the source of truth.
            pass
        token = current_language.set(self.language)
        try:
            return await handler(event, data)
        finally:
            current_language.reset(token)


def create_router(backend, config):
    router = Router()
    owner_only = OwnerOnly(config.owner_telegram_id, backend)
    router.message.outer_middleware(owner_only)
    router.callback_query.outer_middleware(owner_only)

    async def show(event, text, rows):
        if not any(data == "languages" for row in rows for _, data in row):
            rows = rows + [[(tr("language_button"), "languages")]]
        text = text[:3900]
        if isinstance(event, CallbackQuery):
            try:
                await event.message.edit_text(text, reply_markup=keyboard(rows), parse_mode=None)
            except TelegramBadRequest as e:
                if "message is not modified" not in str(e):
                    await event.message.answer(text, reply_markup=keyboard(rows), parse_mode=None)
        else:
            await event.answer(text, reply_markup=keyboard(rows), parse_mode=None)

    async def home(event):
        cfg = (await backend.call("GET", "/settings"))["values"]
        current_language.set(cfg.get("language", "en"))
        diag = await backend.call("GET", "/diagnostics")
        active = any(c["enabled"] and c["can_reply"] for c in diag["connections"])
        text = tr(
            "home",
            status=tr("enabled" if cfg["enabled"] else "disabled"),
            mode=setting_text("mode", cfg["mode"]),
            provider=cfg["provider"],
            model=cfg["model"] or tr("not_selected"),
            business=tr("connected" if active else "no_permission"),
            count=diag["conversations"],
        )
        rows = [[(tr("title." + k), f"group:{k}:0")] for k in ("auto", "ai", "prompt")]
        rows += [
            [(tr("contacts_button"), "contacts:0")],
            [(tr("title.memory"), "group:memory:0")],
            [(tr("providers_button"), "providers")],
            [(tr("drafts_button"), "drafts:0")],
            [(tr("authorship_button"), "authorship")],
            [(tr("title.extra"), "group:extra:0")],
            [(tr("stats_button"), "stats")],
            [(tr("diagnostics_button"), "diagnostics")],
        ]
        await show(event, text, rows)

    @router.message(Command("start", "menu", "cancel"))
    async def start(message: Message, state: FSMContext):
        await state.clear()
        try:
            await home(message)
        except BackendError as e:
            await message.answer(tr("api_unavailable", error=error_text(e.code)))

    async def language_page(event):
        rows = [
            [(("✓ " if code == current_language.get() else "") + name, f"language:{code}")]
            for code, name in LANGUAGES.items()
        ]
        await show(event, tr("language_picker"), rows + [[(tr("home_button"), "home")]])

    async def authorship_page(event, name=None):
        if name is None:
            name = (await event.bot.get_my_name(language_code="")).name
        values = (await backend.call("GET", "/settings"))["values"]
        await show(
            event,
            tr(
                "authorship_page",
                name=name,
                signature=compact(values["ai_signature"]),
                label=values["ai_label"] or "—",
            ),
            [
                [(tr("bot_name_button"), "authorship:name")],
                [(tr("field.ai_signature"), "edit:ai_signature")],
                [(tr("field.ai_label"), "edit:ai_label")],
                [(tr("home_button"), "home")],
            ],
        )

    @router.message(Command("language"))
    async def choose_language(message: Message, state: FSMContext):
        await state.clear()
        await language_page(message)

    @router.callback_query()
    async def navigate(cb: CallbackQuery, state: FSMContext):
        await cb.answer()
        data = cb.data or ""
        # Navigation cancels pending text input but retains cached model identifiers.
        await state.set_state(None)
        if not data.startswith("confirmed:"):
            await state.update_data(confirmation=None)
        try:
            if data == "home":
                await home(cb)
            elif data == "authorship":
                await authorship_page(cb)
            elif data == "authorship:name":
                name = (await cb.bot.get_my_name(language_code="")).name
                await state.set_state(Input.value)
                await state.update_data(scope="bot_name", field="bot_name")
                await show(
                    cb,
                    tr("bot_name_edit", name=name),
                    [[(tr("cancel"), "authorship")]],
                )
            elif data == "languages":
                await language_page(cb)
            elif data.startswith("language:"):
                language = data.split(":", 1)[1]
                if language not in LANGUAGES:
                    raise ValueError("unsupported_language")
                await backend.call("PATCH", "/settings", json={"values": {"language": language}})
                current_language.set(language)
                owner_only.language = language
                await state.clear()
                await home(cb)
            elif data.startswith("group:"):
                _, group, page_text = data.split(":")
                page = max(0, int(page_text))
                values = (await backend.call("GET", "/settings"))["values"]
                fields = GROUPS[group][page * 6 : (page + 1) * 6]
                rows = [
                    [(f"{tr('field.' + k)} · {compact(values[k], field=k)}", f"edit:{k}")] for k in fields
                ]
                nav = []
                if page:
                    nav.append(("←", f"group:{group}:{page - 1}"))
                if (page + 1) * 6 < len(GROUPS[group]):
                    nav.append(("→", f"group:{group}:{page + 1}"))
                if nav:
                    rows.append(nav)
                if group == "prompt":
                    rows += [
                        [(tr("rules_button"), "preview")],
                        [(tr("test_prompt_button"), "test")],
                        [(tr("reset_button"), "confirm:settings")],
                    ]
                await show(
                    cb,
                    tr("title." + group) + "\n\n" + tr("group_hint"),
                    rows + [[(tr("home_button"), "home")]],
                )
            elif data.startswith("edit:"):
                field = data.split(":", 1)[1]
                values = (await backend.call("GET", "/settings"))["values"]
                rows = []
                if field in CHOICES:
                    rows = [[(tr("choice." + value), f"set:{field}:{value}")] for value in CHOICES[field]]
                elif isinstance(values[field], bool):
                    rows = [[(tr("enable"), f"set:{field}:true"), (tr("disable"), f"set:{field}:false")]]
                else:
                    await state.set_state(Input.value)
                    await state.update_data(field=field, scope="owner")
                await show(
                    cb,
                    tr("edit_value", label=tr("field." + field), value=compact(values[field], 2500, field)),
                    rows + [[(tr("cancel"), "home")]],
                )
            elif data.startswith("set:"):
                _, field, value = data.split(":", 2)
                parsed = {"true": True, "false": False}.get(value, value)
                await backend.call("PATCH", "/settings", json={"values": {field: parsed}})
                await home(cb)
            elif data == "providers":
                cfg = await backend.call("GET", "/settings")
                rows = [[(name, f"preset:{name}")] for name in PRESETS]
                rows += [
                    [(tr("server_button"), "edit:base_url"), (tr("timeout_button"), "edit:timeout")],
                    [(tr("key_button"), "key")],
                    [(tr("models_refresh"), "models")],
                    [(tr("manual_model_button"), "edit:model")],
                    [(tr("test_generation_button"), "test")],
                    [("🏠", "home")],
                ]
                await show(
                    cb,
                    tr(
                        "provider_info",
                        provider=cfg["values"]["provider"],
                        url=cfg["values"]["base_url"],
                        key=tr("saved" if cfg["has_api_key"] else "not_set"),
                    ),
                    rows,
                )
            elif data.startswith("preset:"):
                name = data.split(":")[1]
                await backend.call(
                    "PATCH",
                    "/settings",
                    json={"values": {"provider": name, "base_url": PRESETS[name], "model": ""}},
                )
                await home(cb)
            elif data == "key":
                await state.set_state(Input.value)
                await state.update_data(field="key", scope="key")
                await show(
                    cb,
                    tr("key_input"),
                    [[(tr("cancel"), "home")]],
                )
            elif data == "models":
                result = await backend.call("GET", "/models")
                models = result["models"]
                await state.update_data(models=models, models_scope=result["scope"])
                await model_page(cb, models, 0)
            elif data.startswith("modelpage:"):
                models = (await state.get_data()).get("models", [])
                await model_page(cb, models, int(data.split(":")[1]))
            elif data.startswith("model:"):
                cached = await state.get_data()
                models = cached.get("models", [])
                index = int(data.split(":")[1])
                if not 0 <= index < len(models):
                    raise BackendError("stale_models")
                current = await backend.call("GET", "/settings")
                scope = {key: current["values"][key] for key in ("provider", "base_url")}
                if cached.get("models_scope") != scope:
                    raise BackendError("stale_models")
                await backend.call(
                    "PATCH",
                    "/settings",
                    json={"values": {"model": models[index]}, "expected_revision": current["revision"]},
                )
                await home(cb)
            elif data in {"test", "preview"}:
                values = (await backend.call("GET", "/settings"))["values"]
                if data == "preview":
                    await show(
                        cb,
                        tr("preview", prompt=values["owner_prompt"]),
                        [[(tr("test_button"), "test"), ("🏠", "home")]],
                    )
                else:
                    await state.set_state(Input.value)
                    await state.update_data(scope="test", field="test")
                    await show(
                        cb,
                        tr("test_input"),
                        [[(tr("cancel"), "home")]],
                    )
            elif data.startswith("contacts:"):
                page = max(0, int(data.split(":")[1]))
                result = await backend.call("GET", f"/conversations?offset={page * 8}")
                rows = [
                    [(f"{c['name'] or c['contact_id']} · {c['contact_id']}", f"contact:{c['id']}")]
                    for c in result["items"]
                ]
                nav = []
                if page:
                    nav.append(("←", f"contacts:{page - 1}"))
                if result["more"]:
                    nav.append(("→", f"contacts:{page + 1}"))
                if nav:
                    rows.append(nav)
                await show(cb, tr("contacts"), rows + [[("🏠", "home")]])
            elif data.startswith("contact:"):
                await contact_page(cb, data.split(":")[1])
            elif data.startswith("ce:"):
                _, cid, field = data.split(":")
                c = await backend.call("GET", f"/conversations/{cid}")
                if isinstance(c["settings"][field], bool):
                    rows = [[(tr("yes"), f"cs:{cid}:{field}:1"), (tr("no"), f"cs:{cid}:{field}:0")]]
                else:
                    await state.set_state(Input.value)
                    await state.update_data(scope="contact", cid=cid, field=field)
                    rows = []
                await show(
                    cb,
                    tr(
                        "contact_edit",
                        label=tr("field." + field),
                        value=compact(c["settings"][field], 2000, field),
                    ),
                    rows + [[(tr("back_contact"), f"contact:{cid}")]],
                )
            elif data.startswith("cs:"):
                _, cid, field, value = data.split(":")
                await backend.call("PATCH", f"/conversations/{cid}", json={"values": {field: value == "1"}})
                await contact_page(cb, cid)
            elif data.startswith("summary:"):
                cid = data.split(":")[1]
                result = await backend.call("GET", f"/conversations/{cid}")
                entries = result["facts"] or result["summary"]
                await show(
                    cb,
                    tr(
                        "quotes",
                        quotes="\n\n".join(f"ID {e['speaker_id']}: {e['quote'][:400]}" for e in entries[:6]),
                    ),
                    [[(tr("pin_button"), f"pin:{cid}")], [("←", f"contact:{cid}")]],
                )
            elif data.startswith("pin:"):
                cid = data.split(":")[1]
                await state.set_state(Input.value)
                await state.update_data(scope="pin", cid=cid, field="message_id")
                await show(
                    cb,
                    tr("pin_input"),
                    [[(tr("cancel"), f"contact:{cid}")]],
                )
            elif data.startswith("import:"):
                cid = data.split(":")[1]
                await state.set_state(Input.document)
                await state.update_data(cid=cid)
                await show(
                    cb,
                    tr("import_input"),
                    [[(tr("cancel"), f"contact:{cid}")]],
                )
            elif data.startswith("export:"):
                cid = data.split(":")[1]
                with tempfile.TemporaryDirectory() as folder:
                    path = Path(folder) / "history.json"
                    import aiofiles

                    async with backend.http.stream("GET", f"/api/v1/conversations/{cid}/export") as response:
                        if response.is_error:
                            raise BackendError("export_failed")
                        size = 0
                        async with aiofiles.open(path, "wb") as f:
                            async for chunk in response.aiter_bytes():
                                size += len(chunk)
                                if size > 45_000_000:
                                    raise BackendError("export_too_large")
                                await f.write(chunk)
                    await cb.message.answer_document(
                        FSInputFile(path),
                        caption=tr("export_caption"),
                        protect_content=True,
                    )
            elif data.startswith("confirm:"):
                target = data.split(":", 1)[1]
                await state.update_data(confirmation={"target": target, "expires": time.time() + 300})
                await show(
                    cb,
                    tr("confirm_action"),
                    [[(tr("confirm_button"), f"confirmed:{target}")], [(tr("cancel"), "home")]],
                )
            elif data.startswith("confirmed:"):
                target = data.split(":", 1)[1]
                confirmation = (await state.get_data()).get("confirmation")
                # Consume before the request: an old button must never erase new
                # history after a previous action, cancel, or expired FSM state.
                await state.update_data(confirmation=None)
                if (
                    not confirmation
                    or confirmation["target"] != target
                    or confirmation["expires"] < time.time()
                ):
                    raise ValueError("stale_confirmation")
                if target == "settings":
                    await backend.call("POST", "/settings/reset", json={"confirm": True})
                else:
                    action, cid = target.split(":")
                    if action == "clear":
                        await backend.call("DELETE", f"/conversations/{cid}/history", json={"confirm": True})
                    elif action == "reset":
                        await backend.call("POST", f"/conversations/{cid}/reset", json={"confirm": True})
                await home(cb)
            elif data.startswith("drafts:"):
                page = max(0, int(data.split(":")[1]))
                result = await backend.call("GET", f"/jobs?offset={page * 8}")
                rows = [
                    [(f"{state_text(j['state'])} · {j['id'][:8]}", f"draft:{j['id']}")]
                    for j in result["items"]
                ]
                nav = []
                if page:
                    nav.append(("←", f"drafts:{page - 1}"))
                if result["more"]:
                    nav.append(("→", f"drafts:{page + 1}"))
                if nav:
                    rows.append(nav)
                await show(
                    cb,
                    tr("drafts"),
                    rows + [[("🏠", "home")]],
                )
            elif data.startswith("draft:"):
                jid = data.split(":")[1]
                j = await backend.call("GET", f"/jobs/{jid}")
                rows = []
                if j["state"] == "awaiting_approval":
                    rows = [
                        [
                            (tr("send_button"), f"act:approve:{jid}"),
                            (tr("reject_button"), f"act:reject:{jid}"),
                        ]
                    ]
                elif j["state"] == "unknown":
                    rows = [[(tr("ack_button"), f"act:acknowledge:{jid}")]]
                notice = tr("unknown_notice") if j["state"] == "unknown" else ""
                await show(
                    cb,
                    tr(
                        "draft",
                        contact=j["contact_id"],
                        state=state_text(j["state"]),
                        error=error_text(j["error"]) if j["error"] else "—",
                        text=j["text"][:2800],
                        notice=notice,
                    ),
                    rows + [[(tr("back_drafts"), "drafts:0")]],
                )
            elif data.startswith("act:"):
                _, action, jid = data.split(":")
                await backend.call("POST", f"/jobs/{jid}/{action}", json={"confirm": True})
                await home(cb)
            elif data in {"stats", "diagnostics"}:
                d = await backend.call("GET", "/diagnostics")
                if data == "diagnostics":
                    d["health"] = await backend.call("GET", "/health")
                    try:
                        d["llm_models_available"] = len((await backend.call("GET", "/models"))["models"])
                    except BackendError as e:
                        d["llm"] = e.code
                await show(
                    cb,
                    tr("stats_button" if data == "stats" else "diagnostics_button")
                    + "\n\n"
                    + localized_report(d)[:3500],
                    [[(tr("refresh"), data), ("🏠", "home")]],
                )
            else:
                await home(cb)
        except TelegramAPIError:
            if data not in {"authorship", "authorship:name"}:
                raise
            await show(cb, tr("bot_name_unavailable"), [[(tr("home_button"), "home")]])
        except (BackendError, ValueError, KeyError, IndexError) as e:
            code = e.code if isinstance(e, BackendError) else "invalid_input"
            await show(
                cb,
                tr("action_failed", error=error_text(code)),
                [[(tr("home_button"), "home")]],
            )

    async def model_page(event, models, page):
        rows = [[(m[:60], f"model:{i}")] for i, m in enumerate(models) if page * 8 <= i < (page + 1) * 8]
        nav = []
        if page:
            nav.append(("←", f"modelpage:{page - 1}"))
        if (page + 1) * 8 < len(models):
            nav.append(("→", f"modelpage:{page + 1}"))
        if nav:
            rows.append(nav)
        await show(
            event,
            tr("models") if models else tr("no_models"),
            rows + [[(tr("refresh"), "models"), ("←", "providers")]],
        )

    async def contact_page(event, cid):
        c = await backend.call("GET", f"/conversations/{cid}")
        fields = ["enabled", "whitelisted", "blacklisted", "share_profile", "prompt"]
        rows = [
            [(f"{tr('field.' + k)} · {compact(c['settings'][k], field=k)}", f"ce:{cid}:{k}")] for k in fields
        ]
        rows += [
            [(tr("summary_button"), f"summary:{cid}")],
            [(tr("import_button"), f"import:{cid}"), (tr("export_button"), f"export:{cid}")],
            [(tr("clear_memory"), f"confirm:clear:{cid}")],
            [(tr("reset_button"), f"confirm:reset:{cid}")],
            [(tr("back_contacts"), "contacts:0")],
        ]
        await show(
            event,
            tr(
                "contact",
                name=c["name"],
                id=c["contact_id"],
                count=c["messages"],
                activity=c["activity_at"],
                paused=c["paused_until"] or "—",
                facts=len(c["facts"]),
            ),
            rows,
        )

    @router.message(Input.value, F.text)
    async def input_value(message: Message, state: FSMContext):
        data = await state.get_data()
        value = "" if message.text == "/empty" else message.text
        try:
            scope, field = data["scope"], data["field"]
            if scope == "bot_name":
                name = value.strip()
                if not 1 <= len(name) <= 64 or not all(c.isprintable() for c in name):
                    await message.answer(tr("bot_name_invalid"))
                    return
                try:
                    await message.bot.set_my_name(name=name, language_code="")
                except TelegramAPIError:
                    # A lost acknowledgement can follow a successful change.
                    # Do not claim a failure or expose the upstream error body.
                    await message.answer(tr("bot_name_save_failed"))
                    return
                await state.clear()
                await authorship_page(message, name=name)
                return
            elif scope == "key":
                await backend.call("PUT", "/providers/key", json={"value": value})
                try:
                    await message.delete()
                except TelegramBadRequest:
                    pass
            elif scope == "test":
                result = await backend.call("POST", "/generation/test", json={"text": value})
                await state.clear()
                await show(message, tr("test_result", text=result["text"][:3500]), [[("🏠", "home")]])
                return
            elif scope == "pin":
                await backend.call("POST", f"/context/{data['cid']}/facts", json={"message_id": value})
            else:
                if scope == "owner":
                    kind = OwnerSettings.model_fields[field].annotation
                    if kind is int:
                        value = int(value)
                    elif kind is float or field in {"temperature", "top_p"}:
                        value = None if value == "null" else float(value)
                path = "/settings" if scope == "owner" else f"/conversations/{data['cid']}"
                await backend.call("PATCH", path, json={"values": {field: value}})
            await state.clear()
            await home(message)
        except (BackendError, ValueError) as e:
            await message.answer(
                tr(
                    "value_failed",
                    error=error_text(e.code if isinstance(e, BackendError) else "invalid_number"),
                )
            )

    @router.message(Input.document, F.document)
    async def upload(message: Message, state: FSMContext):
        document = message.document
        if not document.file_size or document.file_size > 19_000_000:
            await message.answer(tr("file_too_large"))
            return
        cid = (await state.get_data())["cid"]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "import.json"
            await message.bot.download(document, destination=path)
            import aiofiles

            async def content():
                async with aiofiles.open(path, "rb") as f:
                    while chunk := await f.read(65536):
                        yield chunk

            try:
                result = await backend.call(
                    "POST",
                    f"/conversations/{cid}/import",
                    content=content(),
                    headers={"Content-Type": "application/json"},
                )
                await state.clear()
                await message.answer(tr("import_done", result=localized_report(result)))
            except BackendError as e:
                await message.answer(tr("import_failed", error=error_text(e.code)))

    @router.message()
    async def help_message(message: Message):
        await message.answer(tr("help"))

    return router

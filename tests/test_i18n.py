import ast
import importlib.util
import re
from pathlib import Path
from string import Formatter
from unittest.mock import AsyncMock

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from pydantic import ValidationError
from sqlalchemy import select

from app.defaults import DEFAULT_OWNER_PROMPTS, default_owner_prompt
from app.i18n import CATALOGS, LANGUAGES, current_language, error_text, tr
from app.models import Job, Owner
from app.reply import format_reply, strip_ai_signature
from app.schemas import OwnerSettings
from app.ui import GROUPS, localized_report
from tests.conftest import business_update, enable, get_cv
from tests.test_ui import callback_update, message_update, ui_fixture
from tests.test_worker import run_all, worker


def test_catalogs_have_matching_keys_and_format_fields():
    formatter = Formatter()
    for language, catalog in CATALOGS.items():
        assert catalog.keys() == CATALOGS["en"].keys()
        for key, text in catalog.items():
            assert text.strip(), (language, key)
            if language != "ru":
                assert not re.search("[А-Яа-яЁё]", text), (language, key)
            fields = [name for _, name, _, _ in formatter.parse(text) if name is not None]
            expected = [name for _, name, _, _ in formatter.parse(CATALOGS["en"][key]) if name is not None]
            assert sorted(fields) == sorted(expected), (language, key)
            tr(key, language=language, **dict.fromkeys(fields, "Example"))


def test_all_literal_translation_keys_exist():
    for path in Path("app").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "tr"
                and node.args
                and isinstance(node.args[0], ast.Constant)
            ):
                assert node.args[0].value in CATALOGS["en"], (path, node.lineno)
    for fields in GROUPS.values():
        for field in fields:
            assert "field." + field in CATALOGS["en"]


def test_english_defaults_and_safe_errors():
    settings = OwnerSettings()
    assert settings.language == "en"
    assert settings.owner_prompt == "Keep replies brief and friendly, and use the other person's language."
    assert tr("cancel", language="unsupported") == "Cancel"
    with pytest.raises(ValidationError):
        OwnerSettings(language="de")
    assert settings.manual_pause_seconds == 180
    assert settings.owner_prompt_is_default
    assert "PRIVATE" not in error_text("PRIVATE provider response")
    assert "503" in error_text("provider_http_503", language="fr")


@pytest.mark.parametrize("language", LANGUAGES)
def test_signatures_strip_across_languages(language):
    text = format_reply("Hello", "model-v1", language=language)
    assert tr("signature", language=language) in text
    assert strip_ai_signature(text) == "Hello"
    updated = format_reply(text, "model-v2", language="es")
    assert updated == "Hello" + tr("signature", language="es") + "model-v2"


@pytest.mark.parametrize("language", LANGUAGES)
async def test_all_screens_and_inputs_use_saved_language(client, config, events, db, monkeypatch, language):
    await events.ingest(business_update())
    cv = await get_cv(db)
    async with db.transaction() as session:
        job = await session.scalar(select(Job))
        job.state, job.error = "unknown", "send_result_unknown"
        jid = job.id
    monkeypatch.setattr("app.api.Provider.models", AsyncMock(return_value=["example-model"]))
    monkeypatch.setattr("app.api.Provider.generate", AsyncMock(return_value="Preview response"))
    async with ui_fixture(client, config) as (dispatcher, bot, telegram):
        await dispatcher.feed_update(bot, callback_update(f"language:{language}"))
        assert (
            tr("enabled", language=language) in telegram.calls[-1].text
            or tr("disabled", language=language) in telegram.calls[-1].text
        )
        saved = (await client.get("/api/v1/settings")).json()["values"]
        assert saved["language"] == language
        callbacks = [
            "home",
            "languages",
            "providers",
            "models",
            "modelpage:0",
            "preview",
            "test",
            "key",
            "contacts:0",
            f"contact:{cv.id}",
            f"summary:{cv.id}",
            f"pin:{cv.id}",
            f"import:{cv.id}",
            f"confirm:clear:{cv.id}",
            "confirm:settings",
            "drafts:0",
            f"draft:{jid}",
            "stats",
            "diagnostics",
        ]
        callbacks += [f"group:{group}:0" for group in GROUPS]
        callbacks += [f"group:auto:{page}" for page in (1, 2)]
        callbacks += [f"edit:{field}" for fields in GROUPS.values() for field in fields]
        callbacks += [
            f"ce:{cv.id}:{field}"
            for field in ("enabled", "whitelisted", "blacklisted", "share_profile", "prompt")
        ]
        for uid, callback in enumerate(callbacks, 200):
            await dispatcher.feed_update(bot, callback_update(callback, uid=uid))
            response = telegram.calls[-1]
            assert error_text("invalid_input", language=language) not in response.text, callback
            buttons = [b for row in response.reply_markup.inline_keyboard for b in row]
            assert any(
                b.callback_data == "languages" and b.text == tr("language_button", language=language)
                for b in buttons
            ), callback
            assert all(len(b.callback_data.encode()) <= 64 for b in buttons)
        await dispatcher.feed_update(bot, callback_update("edit:delay_min", uid=400))
        await dispatcher.feed_update(bot, message_update("not a number", uid=401))
        assert error_text("invalid_number", language=language) in telegram.calls[-1].text
        await dispatcher.feed_update(bot, message_update("/language", uid=402))
        assert telegram.calls[-1].text == tr("language_picker", language=language)
        # Switching language cancels input without changing the prompt or pending value.
        assert (await client.get("/api/v1/settings")).json()["values"]["owner_prompt"] == saved[
            "owner_prompt"
        ]
        await dispatcher.feed_update(bot, callback_update("test", uid=403))
        await dispatcher.feed_update(bot, message_update("Test", uid=404))
        assert telegram.calls[-1].text == tr("test_result", language=language, text="Preview response")
        await dispatcher.feed_update(bot, callback_update("language:bogus", uid=405))
        assert error_text("invalid_input", language=language) in telegram.calls[-1].text
        assert (await client.get("/api/v1/settings")).json()["values"]["language"] == language
    # Recreate router and FSM storage: locale comes from the database.
    async with ui_fixture(client, config) as (dispatcher, bot, telegram):
        await dispatcher.feed_update(bot, message_update(uid=500))
        assert tr("disabled", language=language) in telegram.calls[-1].text
    assert current_language.get() == "en"


async def test_language_reset_and_custom_prompt_preservation(client):
    assert (await client.patch("/api/v1/settings", json={"values": {"language": "xx"}})).status_code == 422
    await client.patch(
        "/api/v1/settings", json={"values": {"language": "fr", "owner_prompt": "My own style"}}
    )
    await client.patch("/api/v1/settings", json={"values": {"language": "zh"}})
    assert (await client.get("/api/v1/settings")).json()["values"]["owner_prompt"] == "My own style"
    await client.post("/api/v1/settings/reset", json={"confirm": True})
    values = (await client.get("/api/v1/settings")).json()["values"]
    assert values["language"] == "zh"
    assert values["owner_prompt"] == default_owner_prompt("zh")
    assert values["owner_prompt_is_default"]
    assert values["manual_pause_seconds"] == 180


@pytest.mark.parametrize("language", LANGUAGES)
def test_localized_schema_defaults_and_legacy_prompts(language):
    defaults = OwnerSettings(language=language)
    assert defaults.owner_prompt == default_owner_prompt(language)
    assert defaults.owner_prompt_is_default
    for old_prompt in DEFAULT_OWNER_PROMPTS.values():
        legacy = OwnerSettings(language=language, owner_prompt=old_prompt)
        assert legacy.owner_prompt == default_owner_prompt(language)
        assert legacy.owner_prompt_is_default
    for custom in ("My custom instructions", "", default_owner_prompt("en") + " "):
        settings = OwnerSettings(language=language, owner_prompt=custom)
        assert settings.owner_prompt == custom
        assert not settings.owner_prompt_is_default


async def test_language_changes_translate_only_default_prompts(client, db):
    for language in ("ru", "zh", "fr", "es", "en", "ru"):
        result = await client.patch("/api/v1/settings", json={"values": {"language": language}})
        assert result.status_code == 200
        values = result.json()["values"]
        assert values["owner_prompt"] == default_owner_prompt(language)
        assert values["owner_prompt_is_default"]
        async with db.sessions() as session:
            assert (await session.get(Owner, 111)).settings["owner_prompt"] == default_owner_prompt(language)
    # Explicit input is custom even if it matches a built-in text or is empty.
    for custom in ("Use my own style", "", default_owner_prompt("ru"), default_owner_prompt("en")):
        await client.patch("/api/v1/settings", json={"values": {"owner_prompt": custom}})
        for language in LANGUAGES:
            values = (await client.patch("/api/v1/settings", json={"values": {"language": language}})).json()[
                "values"
            ]
            assert values["owner_prompt"] == custom
            assert not values["owner_prompt_is_default"]
    # A prompt submitted together with a language change also stays user-owned.
    values = (
        await client.patch(
            "/api/v1/settings",
            json={"values": {"language": "fr", "owner_prompt": default_owner_prompt("en")}},
        )
    ).json()["values"]
    assert values["owner_prompt"] == default_owner_prompt("en")
    assert not values["owner_prompt_is_default"]


async def test_fsm_edited_prompt_survives_language_switch(client, config):
    async with ui_fixture(client, config) as (dispatcher, bot, telegram):
        await dispatcher.feed_update(bot, callback_update("language:ru"))
        await dispatcher.feed_update(bot, callback_update("edit:owner_prompt", uid=102))
        assert default_owner_prompt("ru") in telegram.calls[-1].text
        await dispatcher.feed_update(bot, message_update("Пиши в моём стиле", uid=103))
        await dispatcher.feed_update(bot, callback_update("language:fr", uid=104))
        await dispatcher.feed_update(bot, callback_update("edit:owner_prompt", uid=105))
        assert "Пиши в моём стиле" in telegram.calls[-1].text
        values = (await client.get("/api/v1/settings")).json()["values"]
        assert values["owner_prompt"] == "Пиши в моём стиле"
        assert not values["owner_prompt_is_default"]


@pytest.mark.parametrize("language", LANGUAGES)
async def test_worker_notifications_and_signatures(events, db, redis, telegram, language):
    await enable(db, mode="approval", language=language, ai_signature=True)
    await events.ingest(business_update())
    w, _ = worker(db, redis, telegram)
    await run_all(w)
    await w.notifications()
    args = telegram.send_message.call_args
    assert args.args[0] == 111
    assert tr("open_reply", language=language) == args.kwargs["reply_markup"].inline_keyboard[0][0].text
    async with db.sessions() as session:
        job = await session.scalar(select(Job))
        assert job.state == "awaiting_approval"
        assert tr("signature", language=language) in job.output
        assert args.args[1] == tr(
            "notification",
            language=language,
            id=job.id,
            state=tr("state.awaiting_approval", language=language),
        )


async def test_existing_settings_data_migration_preserves_custom_data(db):
    spec = importlib.util.spec_from_file_location(
        "language_migration", "migrations/versions/d901e7a2c310_interface_languages.py"
    )
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    async with db.transaction() as session:
        owner = await session.get(Owner, 111)
        owner.settings = {
            "owner_prompt": "Отвечай кратко и дружелюбно на языке собеседника.",
            "enabled": True,
        }
        session.add(
            Owner(
                id=112,
                settings={"owner_prompt": "Custom prompt", "language": "es"},
                encrypted_llm_key="unchanged",
            )
        )

    def upgrade(connection):
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()

    async with db.engine.begin() as connection:
        await connection.run_sync(upgrade)
        await connection.run_sync(upgrade)
    async with db.sessions() as session:
        owner, custom = await session.get(Owner, 111), await session.get(Owner, 112)
        assert owner.settings == {
            "owner_prompt": OwnerSettings().owner_prompt,
            "language": "en",
            "enabled": True,
        }
        assert custom.settings == {"owner_prompt": "Custom prompt", "language": "es"}
        assert custom.encrypted_llm_key == "unchanged"


def test_report_labels_and_errors_are_translated():
    token = current_language.set("fr")
    try:
        report = localized_report(
            {"jobs": {"unknown": 2}, "last_error": "provider_timeout", "complete": True}
        )
        assert tr("report.jobs") in report
        assert tr("state.unknown") in report
        assert error_text("provider_timeout") in report
        assert tr("yes") in report
    finally:
        current_language.reset(token)


async def test_localized_defaults_migration_preserves_custom_prompts_and_pauses(db):
    spec = importlib.util.spec_from_file_location(
        "localized_defaults_migration", "migrations/versions/e2a6f193bd04_localized_default_prompts.py"
    )
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    samples = [
        (
            {"language": code, "owner_prompt": default_owner_prompt("en"), "manual_pause_seconds": 1800},
            default_owner_prompt(code),
            True,
            180,
        )
        for code in LANGUAGES
    ]
    samples += [
        (
            {"language": "ru", "owner_prompt": "Мой промпт", "manual_pause_seconds": 45},
            "Мой промпт",
            False,
            45,
        ),
        ({"language": "fr", "owner_prompt": "", "manual_pause_seconds": 0}, "", False, 0),
        ({"language": "es"}, default_owner_prompt("es"), True, 180),
        (
            {"language": "en", "owner_prompt": default_owner_prompt("ru")},
            default_owner_prompt("en"),
            True,
            180,
        ),
        (
            {"language": "ru", "owner_prompt": default_owner_prompt("en"), "owner_prompt_is_default": False},
            default_owner_prompt("en"),
            False,
            180,
        ),
    ]
    async with db.transaction() as session:
        for owner_id, (settings, _, _, _) in enumerate(samples, 200):
            session.add(Owner(id=owner_id, settings=settings, encrypted_llm_key="do-not-touch"))

    def run(connection, action):
        with Operations.context(MigrationContext.configure(connection)):
            getattr(migration, action)()

    async with db.engine.begin() as connection:
        await connection.run_sync(run, "upgrade")
        await connection.run_sync(run, "upgrade")
    async with db.sessions() as session:
        for owner_id, (_, prompt, is_default, pause) in enumerate(samples, 200):
            owner = await session.get(Owner, owner_id)
            assert owner.settings["owner_prompt"] == prompt
            assert owner.settings["owner_prompt_is_default"] is is_default
            assert owner.settings["manual_pause_seconds"] == pause
            assert owner.encrypted_llm_key == "do-not-touch"
            assert owner.settings_revision == 1  # One update; the second upgrade is a no-op.
    async with db.engine.begin() as connection:
        await connection.run_sync(run, "downgrade")
    async with db.sessions() as session:
        for owner_id, (_, prompt, _, pause) in enumerate(samples, 200):
            owner = await session.get(Owner, owner_id)
            assert "owner_prompt_is_default" not in owner.settings
            assert owner.settings["owner_prompt"] == prompt
            assert owner.settings["manual_pause_seconds"] == pause
            assert owner.settings["language"] != "ru"

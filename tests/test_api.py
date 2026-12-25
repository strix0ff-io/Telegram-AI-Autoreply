from sqlalchemy import select

from app.models import Job, Owner
from tests.conftest import business_update, get_cv


async def test_api_and_docs_require_authorization(client):
    for path in ("/api/v1/settings", "/api/v1/conversations", "/openapi.json", "/docs"):
        assert (await client.get(path, headers={"Authorization": "Bearer wrong"})).status_code == 401
    assert (await client.get("/live", headers={"Authorization": ""})).status_code == 200
    assert (await client.get("/openapi.json")).status_code == 200


async def test_settings_validated_and_persistent(client, db):
    response = await client.patch("/api/v1/settings", json={"values": {"owner_prompt": "коротко"}})
    assert response.status_code == 200
    assert (await client.get("/api/v1/settings")).json()["values"]["owner_prompt"] == "коротко"
    assert (await client.patch("/api/v1/settings", json={"values": {"no_such_field": 1}})).status_code == 422
    assert (
        await client.patch("/api/v1/settings", json={"values": {"base_url": "http://metadata/v1"}})
    ).status_code == 422
    async with db.sessions() as s:
        assert (await s.get(Owner, 111)).settings["owner_prompt"] == "коротко"


async def test_encrypted_secret_not_exposed_and_cleared_on_origin_change(client, db):
    assert (await client.put("/api/v1/providers/key", json={"value": "PRIVATE-LLM-KEY"})).status_code == 200
    assert "PRIVATE-LLM-KEY" not in (await client.get("/api/v1/settings")).text
    async with db.sessions() as s:
        value = (await s.get(Owner, 111)).encrypted_llm_key
        assert value != "PRIVATE-LLM-KEY" and db.decrypt(value) == "PRIVATE-LLM-KEY"
    assert (
        await client.patch("/api/v1/settings", json={"values": {"base_url": "http://127.0.0.1:11434/v1"}})
    ).status_code == 200
    assert not (await client.get("/api/v1/settings")).json()["has_api_key"]


async def test_export_clear_and_confirmation(client, events, db):
    await events.ingest(business_update())
    cv = await get_cv(db)
    export = await client.get(f"/api/v1/conversations/{cv.id}/export")
    assert export.status_code == 200 and export.json()["messages"][0]["sender_id"] == 222
    path = f"/api/v1/conversations/{cv.id}/history"
    assert (await client.request("DELETE", path, json={"confirm": False})).status_code == 409
    assert (await client.request("DELETE", path, json={"confirm": True})).status_code == 200
    assert not (await client.get(f"/api/v1/conversations/{cv.id}/export")).json()["messages"]


async def test_approval_api_replay_safe(client, events, db):
    await events.ingest(business_update())
    async with db.transaction() as s:
        job = await s.scalar(select(Job))
        job.state, job.output = "awaiting_approval", "Черновик"
        jid = job.id
    assert (await client.post(f"/api/v1/jobs/{jid}/approve", json={"confirm": True})).status_code == 200
    assert (await client.post(f"/api/v1/jobs/{jid}/approve", json={"confirm": True})).status_code == 409


async def test_cursor_durable_and_monotonic(client):
    await client.put("/api/v1/telegram/cursor", json={"offset": 10})
    await client.put("/api/v1/telegram/cursor", json={"offset": 5})
    assert (await client.get("/api/v1/telegram/cursor")).json()["offset"] == 10


async def test_chunked_body_limit(client):
    async def content():
        for _ in range(20):
            yield b"x" * 100000

    r = await client.patch("/api/v1/settings", content=content())
    assert r.status_code in {400, 413, 422}

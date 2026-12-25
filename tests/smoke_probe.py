"""Runs inside the API container; credentials only read from its environment."""

import json
import os
import sys
import time

import httpx

client = httpx.Client(
    base_url="http://api:8000/api/v1",
    trust_env=False,
    timeout=10,
    headers={"Authorization": "Bearer " + os.environ["INTERNAL_API_KEY"]},
)
fake = httpx.Client(base_url="http://fake:8088", trust_env=False, timeout=10)


def call(method, path, **kw):
    r = client.request(method, path, **kw)
    r.raise_for_status()
    return r.json()


def wait(predicate, seconds=30):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if result := predicate():
            return result
        time.sleep(0.3)
    raise AssertionError("smoke deadline exceeded")


if "--persist" in sys.argv:
    assert call("GET", "/settings")["values"]["enabled"]
    assert call("GET", "/diagnostics")["jobs"].get("sent") == 1
    wait(lambda: all(call("GET", "/health").values()))
    print("Docker restart persistence and health: PASS")
    sys.exit()

wait(lambda: all(call("GET", "/health").values()))
defaults = call("GET", "/settings")["values"]
assert defaults["language"] == "en"
assert defaults["owner_prompt"] == "Keep replies brief and friendly, and use the other person's language."
assert defaults["enabled"] is False
assert defaults["manual_pause_seconds"] == 180
print("Fresh Docker deployment defaults (English, disabled, 180-second pause): PASS")
assert call("GET", "/models")["models"] == ["smoke-local-model"]
call(
    "PATCH",
    "/settings",
    json={
        "values": {
            "enabled": True,
            "access_mode": "all",
            "mode": "auto",
            "delay_min": 1.0,
            "delay_max": 1.0,
            "model": "smoke-local-model",
        }
    },
)
timestamp = int(time.time())
connection = {
    "id": "smoke-connection",
    "user": {"id": 111, "first_name": "Owner", "is_bot": False},
    "user_chat_id": 111,
    "date": timestamp,
    "is_enabled": True,
    "rights": {"can_reply": True},
}
fake.post("/test/push", json={"update_id": 1, "business_connection": connection}).raise_for_status()
for i, text in enumerate(["Привет", "Как экзамен?", "Сколько баллов?"], 2):
    fake.post(
        "/test/push",
        json={
            "update_id": i,
            "business_message": {
                "message_id": i,
                "business_connection_id": "smoke-connection",
                "date": timestamp,
                "chat": {"id": 222, "type": "private", "first_name": "Maria"},
                "from": {"id": 222, "first_name": "Maria", "is_bot": False},
                "text": text,
            },
        },
    ).raise_for_status()
wait(lambda: call("GET", "/diagnostics")["jobs"].get("sent") == 1)
sent = [s for s in fake.get("/test/sends").json() if s.get("business_connection_id")]
assert len(sent) == 1 and sent[0]["business_connection_id"] == "smoke-connection"
cid = call("GET", "/conversations")["items"][0]["id"]
history = call("GET", f"/conversations/{cid}/export")["messages"]
assert len(history) == 4 and history[-1]["automation"] == "automatic"
for uid, owner in [(5, 111), (6, 999)]:
    fake.post(
        "/test/push",
        json={
            "update_id": uid,
            "message": {
                "message_id": uid,
                "date": timestamp,
                "chat": {"id": owner, "type": "private"},
                "from": {"id": owner, "is_bot": False, "first_name": "User"},
                "text": "/menu",
            },
        },
    ).raise_for_status()
wait(lambda: any("Telegram-AI-Autoreply" in s["text"] for s in fake.get("/test/sends").json()))
time.sleep(1)
assert not any(str(s["chat_id"]) == "999" for s in fake.get("/test/sends").json())
print(
    json.dumps(
        {
            "docker_pipeline": "PASS",
            "business_sends": 1,
            "history_messages": 4,
            "owner_menu": "PASS",
            "unauthorized_menu": "PASS",
        }
    )
)

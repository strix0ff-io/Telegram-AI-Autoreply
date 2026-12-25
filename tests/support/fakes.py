"""Isolated Docker smoke fixture, never loaded by production services."""

import asyncio
import json
import time
from urllib.parse import parse_qs

from fastapi import FastAPI, Request

app = FastAPI()
updates = []
sends = []
connections = {}


@app.get("/live")
async def live():
    return {"ok": True}


@app.post("/test/push")
async def push(request: Request):
    payload = await request.json()
    if "business_connection" in payload:
        connection = payload["business_connection"]
        connections[connection["id"]] = connection
    updates.append(payload)
    return {"ok": True}


@app.get("/test/sends")
async def sent():
    return sends


@app.api_route("/bot{token}/{method}", methods=["POST", "GET"])
async def telegram(token: str, method: str, request: Request):
    body = (await request.body()).decode()
    values = (
        json.loads(body)
        if request.headers.get("content-type", "").startswith("application/json")
        else {k: v[0] for k, v in parse_qs(body).items()}
    )
    method = method.lower()
    if method == "getme":
        result = {"id": 123456, "is_bot": True, "first_name": "Fake", "username": "smoke_bot"}
    elif method == "getwebhookinfo":
        result = {"url": "", "has_custom_certificate": False, "pending_update_count": 0}
    elif method == "getupdates":
        offset = int(values.get("offset", 0))
        await asyncio.sleep(0.15)
        result = [u for u in updates if u["update_id"] >= offset][:100]
    elif method == "getbusinessconnection":
        result = connections[values["business_connection_id"]]
    elif method in {"sendmessage", "editmessagetext"}:
        sends.append(values)
        result = {
            "message_id": 1000 + len(sends),
            "date": int(time.time()),
            "chat": {"id": int(values["chat_id"]), "type": "private"},
            "from": {"id": 111, "is_bot": False, "first_name": "Owner"},
            "text": values["text"],
        }
    else:
        result = True
    return {"ok": True, "result": result}


@app.get("/v1/models")
async def models():
    return {"data": [{"id": "smoke-local-model"}]}


@app.post("/v1/chat/completions")
async def complete(request: Request):
    body = await request.json()
    assert body["model"] == "smoke-local-model"
    assert body["messages"][0]["role"] == "system"
    return {
        "choices": [
            {
                "message": {"role": "assistant", "content": "Пока не знаю точного результата."},
                "finish_reason": "stop",
            }
        ]
    }

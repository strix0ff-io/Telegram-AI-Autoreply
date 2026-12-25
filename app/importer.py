import asyncio
import re
from datetime import UTC, datetime
from pathlib import Path

import ijson
from sqlalchemy import select

from app.models import Conversation, Message


class ImportErrorDetail(ValueError):
    pass


def exact_integer(value, *, minimum=1):
    """Telegram IDs must never be rounded/coerced, and must fit PostgreSQL BIGINT."""
    if type(value) is int:
        result = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value):
        result = int(value)
    else:
        raise ValueError("invalid_integer")
    if not minimum <= result <= 9223372036854775807:
        raise ValueError("integer_out_of_range")
    return result


def export_events(path: Path):
    # Validate structure in both passes, before ObjectBuilder can retain a large record.
    # A scalar is decoded by ijson first; the API's total file limit also remains necessary.
    depth, record_depth, record_events, record_bytes = 0, None, 0, 0
    try:
        with path.open("rb") as f:
            for prefix, event, value in ijson.parse(f):
                if event in {"start_map", "start_array"}:
                    depth += 1
                    if depth > 64:
                        raise ImportErrorDetail("import_structure_too_deep")
                if prefix in {"messages.item", "chats.list.item.messages.item"} and event == "start_map":
                    record_depth, record_events, record_bytes = depth, 0, 0
                size = len(value.encode("utf-8")) if isinstance(value, str) else 0
                if size > 1_048_576:
                    raise ImportErrorDetail("import_value_too_large")
                if record_depth is not None:
                    record_events += 1
                    record_bytes += size
                    if record_events > 20000 or record_bytes > 1_048_576:
                        raise ImportErrorDetail("import_record_too_large")
                yield prefix, event, value
                if event in {"end_map", "end_array"}:
                    if depth == record_depth:
                        record_depth = None
                    depth -= 1
    except (ijson.JSONError, UnicodeError) as e:
        raise ImportErrorDetail("invalid_telegram_desktop_json") from e


def inspect_export(path: Path) -> dict:
    """Two supported real Desktop layouts; never load chats/messages arrays into memory."""
    chats, current, root, owner_id = [], None, {}, None
    try:
        for prefix, event, value in export_events(path):
            if prefix == "personal_information.user_id" and event in {"number", "string", "boolean", "null"}:
                owner_id = exact_integer(value)
            if prefix == "chats.list.item" and event == "start_map":
                current = {}
            if prefix in {"id", "type", "name"} and event in {"number", "string", "boolean", "null"}:
                root[prefix] = value
            if current is not None and prefix in {
                "chats.list.item.id",
                "chats.list.item.type",
                "chats.list.item.name",
            }:
                if event in {"number", "string", "boolean", "null"}:
                    current[prefix.rsplit(".", 1)[-1]] = value
            if prefix == "chats.list.item" and event == "end_map":
                chats.append(current)
                current = None
                if len(chats) > 10000:
                    raise ImportErrorDetail("too_many_chats")
    except ImportErrorDetail:
        raise
    except (ijson.JSONError, ValueError, TypeError) as e:
        raise ImportErrorDetail("invalid_telegram_desktop_json") from e
    if root.get("type") == "personal_chat":
        chats = [root]
    try:
        chats = [
            {"id": exact_integer(c["id"]), "name": str(c.get("name", ""))[:300], "index": i}
            for i, c in enumerate(chats)
            if c and c.get("type") == "personal_chat" and c.get("id")
        ]
    except (ValueError, TypeError) as e:
        raise ImportErrorDetail("invalid_chat_id") from e
    if not chats:
        raise ImportErrorDetail("no_personal_chats")
    return {"owner_id": owner_id, "chats": chats, "single": root.get("type") == "personal_chat"}


def selected_messages(path: Path, selected_index: int, single: bool):
    chat_index, builder, depth = -1, None, 0
    target = "messages.item" if single else "chats.list.item.messages.item"
    for prefix, event, value in export_events(path):
        if prefix == "chats.list.item" and event == "start_map":
            chat_index += 1
        if not single and chat_index != selected_index:
            continue
        if prefix == target and event == "start_map":
            builder, depth = ijson.common.ObjectBuilder(), 0
        if builder is not None:
            builder.event(event, value)
            if event in {"start_map", "start_array"}:
                depth += 1
            elif event in {"end_map", "end_array"}:
                depth -= 1
                if depth == 0:
                    yield builder.value
                    builder = None


def next_batch(iterator):
    rows = []
    for _ in range(200):
        try:
            rows.append(next(iterator))
        except StopIteration:
            break
    return rows


def parse_message(raw, owner_id, contact_id):
    if raw.get("type") != "message":
        return None, "service"
    sender = raw.get("from_id", "")
    if sender not in (f"user{owner_id}", f"user{contact_id}"):
        return None, "unknown_author"
    try:
        mid = exact_integer(raw["id"])
        if "date_unixtime" in raw:
            sent = datetime.fromtimestamp(exact_integer(raw["date_unixtime"], minimum=0), UTC)
        else:
            sent = datetime.fromisoformat(raw["date"])
            if sent.tzinfo is None:
                raise ValueError("ambiguous_local_time")
        sender_id = int(sender[4:])
        text = raw.get("text", "")
        if isinstance(text, list):
            if not all(
                isinstance(x, str) or (isinstance(x, dict) and isinstance(x.get("text"), str)) for x in text
            ):
                raise ValueError("invalid_rich_text")
            text = "".join(x if isinstance(x, str) else x["text"] for x in text)
        if not isinstance(text, str) or "\0" in text or len(text.encode()) > 131072:
            raise ValueError
        edited = raw.get("edited_unixtime")
        kind = str(raw.get("media_type") or ("photo" if "photo" in raw else "text"))[:30]
        if "\0" in kind:
            raise ValueError
        kind.encode("utf-8")
        return {
            "telegram_id": mid,
            "sender_id": sender_id,
            "direction": "outgoing" if sender_id == owner_id else "incoming",
            "automation": "unknown",
            "text": text,
            "kind": kind,
            "source": "desktop_import",
            "sent_at": sent,
            "edited_at": datetime.fromtimestamp(exact_integer(edited, minimum=0), UTC) if edited else None,
        }, "ok"
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None, "invalid_record"


async def import_export(db, path: Path, conversation_id: str) -> dict:
    if (await asyncio.to_thread(path.stat)).st_size > db.config.import_max_bytes:
        raise ImportErrorDetail("import_too_large")
    meta = await asyncio.to_thread(inspect_export, path)
    owner_id = db.config.owner_telegram_id
    if meta["owner_id"] is not None and meta["owner_id"] != owner_id:
        raise ImportErrorDetail("export_owner_mismatch")
    async with db.sessions() as s:
        cv = await s.get(Conversation, conversation_id)
        if not cv or cv.owner_id != owner_id:
            raise ImportErrorDetail("conversation_not_found")
        contact_id = cv.contact_id
    matches = [c for c in meta["chats"] if c["id"] == contact_id]
    if len(matches) != 1:
        raise ImportErrorDetail("contact_id_not_unique_in_export")
    if meta["owner_id"] is None:
        # A single-chat export has no account metadata. Require numeric evidence of this owner
        # before committing any messages; display names cannot establish the binding.
        def verify_owner():
            return any(
                raw.get("from_id") == f"user{owner_id}"
                for raw in selected_messages(path, matches[0]["index"], meta["single"])
            )

        if not await asyncio.to_thread(verify_owner):
            raise ImportErrorDetail("export_owner_unverifiable")
    iterator = selected_messages(path, matches[0]["index"], meta["single"])
    report = {
        "imported": 0,
        "duplicates": 0,
        "unknown_author": 0,
        "invalid_record": 0,
        "service": 0,
        "owner_id": owner_id,
        "contact_id": contact_id,
        "ambiguous_examples": [],
        "complete": False,
    }
    while batch := await asyncio.to_thread(next_batch, iterator):
        async with db.transaction() as s:
            from app.models import Owner

            await s.get(Owner, owner_id, with_for_update=True)
            cv = await s.get(Conversation, conversation_id, with_for_update=True)
            inserted = 0
            for raw in batch:
                values, reason = parse_message(raw, owner_id, contact_id)
                if values is None:
                    report[reason] += 1
                    if reason != "service" and len(report["ambiguous_examples"]) < 10:
                        report["ambiguous_examples"].append(str(raw.get("id", "?"))[:30])
                    continue
                existing = await s.scalar(
                    select(Message.id).where(
                        Message.conversation_id == cv.id,
                        Message.telegram_id == values["telegram_id"],
                    )
                )
                if existing:
                    report["duplicates"] += 1
                    continue
                s.add(Message(conversation_id=cv.id, **values))
                await s.flush()
                report["imported"] += 1
                inserted += 1
            if inserted:
                cv.revision += 1
    report["complete"] = True
    return report

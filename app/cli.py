import argparse
import asyncio
import json
import secrets
from pathlib import Path

import aiofiles
from cryptography.fernet import Fernet

from app.client import Backend
from app.config import get_config
from app.importer import inspect_export


async def execute(args):
    if args.command == "secrets":
        print("INTERNAL_API_KEY=" + secrets.token_urlsafe(48))
        print("ENCRYPTION_KEY=" + Fernet.generate_key().decode())
        print("POSTGRES_PASSWORD=" + secrets.token_hex(24))
        return
    if args.command == "inspect":
        result = await asyncio.to_thread(inspect_export, Path(args.file))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    backend = Backend(get_config())
    try:
        if args.command == "import":

            async def content():
                async with aiofiles.open(args.file, "rb") as f:
                    while chunk := await f.read(65536):
                        yield chunk

            result = await backend.call(
                "POST",
                f"/conversations/{args.conversation}/import",
                content=content(),
                headers={"Content-Type": "application/json"},
            )
        elif args.command == "export":
            async with backend.http.stream("GET", f"/api/v1/conversations/{args.conversation}/export") as r:
                r.raise_for_status()
                async with aiofiles.open(args.file, "xb") as f:
                    async for chunk in r.aiter_bytes():
                        await f.write(chunk)
            result = {"exported": args.file}
        else:
            result = await backend.call("GET", "/conversations?limit=50")
        print(json.dumps(result, ensure_ascii=False, indent=2))
    finally:
        await backend.close()


def main():
    parser = argparse.ArgumentParser(description="Protected local administration (uses .env credentials)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("secrets", help="Generate new deployment secrets; never commit them")
    commands.add_parser("conversations", help="List up to 50 conversations and their UUIDs")
    inspect = commands.add_parser("inspect", help="List Desktop export chats without importing")
    inspect.add_argument("file")
    for name in ("import", "export"):
        command = commands.add_parser(name)
        command.add_argument("conversation", help="Conversation UUID (not Telegram ID)")
        command.add_argument("file")
    args = parser.parse_args()
    asyncio.run(execute(args))


if __name__ == "__main__":
    main()

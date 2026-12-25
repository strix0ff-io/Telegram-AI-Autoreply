"""Executable migration round trip against a dedicated disposable database."""

import asyncio
import os

import asyncpg
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet


async def reset():
    dsn = os.getenv("TEST_DATABASE_URL", "postgresql+asyncpg://test:test@127.0.0.1:55432/autoreply_test")
    connection = await asyncpg.connect(dsn.replace("+asyncpg", ""))
    try:
        await connection.execute("DROP SCHEMA public CASCADE")
        await connection.execute("CREATE SCHEMA public")
    finally:
        await connection.close()
    return dsn


if __name__ == "__main__":
    # This script deliberately resets only the TEST database, never DATABASE_URL.
    dsn = asyncio.run(reset())
    os.environ.update(
        DATABASE_URL=dsn,
        BOT_TOKEN="123456:TEST_ONLY",
        OWNER_TELEGRAM_ID="111",
        INTERNAL_API_KEY="migration-test-" + "x" * 40,
        POSTGRES_PASSWORD="test",
        ENCRYPTION_KEY=Fernet.generate_key().decode(),
    )
    config = Config("alembic.ini")
    command.upgrade(config, "head")
    command.check(config)
    command.downgrade(config, "base")
    command.upgrade(config, "head")
    command.check(config)
    print("Migration upgrade/check/downgrade/upgrade/check: PASS")

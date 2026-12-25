import argparse
import asyncio
import os

import httpx
from redis.asyncio import Redis


async def check(kind):
    if kind == "api":
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            r = await client.get(
                "http://127.0.0.1:8000/api/v1/health",
                headers={"Authorization": f"Bearer {os.environ['INTERNAL_API_KEY']}"},
            )
            r.raise_for_status()
            body = r.json()
            if not body["postgres"] or not body["redis"]:
                raise SystemExit(1)
    else:
        redis = Redis.from_url(os.environ.get("REDIS_URL", "redis://redis:6379/0"))
        try:
            if not await redis.get(f"health:{kind}"):
                raise SystemExit(1)
        finally:
            await redis.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=["api", "bot", "worker"])
    asyncio.run(check(parser.parse_args().kind))

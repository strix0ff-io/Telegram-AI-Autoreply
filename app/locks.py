import asyncio
from contextlib import asynccontextmanager, suppress
from uuid import uuid4


@asynccontextmanager
async def lease(redis, name: str, seconds: int = 60):
    token = str(uuid4())
    acquired = await redis.set(name, token, nx=True, ex=seconds)
    if not acquired:
        yield False
        return
    parent = asyncio.current_task()

    async def renew():
        while True:
            await asyncio.sleep(seconds / 3)
            try:
                ok = await redis.eval(
                    "if redis.call('get',KEYS[1])==ARGV[1] then return redis.call('expire',KEYS[1],ARGV[2]) else return 0 end",
                    1,
                    name,
                    token,
                    seconds,
                )
                if not ok:
                    parent.cancel()
                    return
            except Exception:
                parent.cancel()
                return

    task = asyncio.create_task(renew())
    try:
        yield True
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        with suppress(Exception):
            await redis.eval(
                "if redis.call('get',KEYS[1])==ARGV[1] then return redis.call('del',KEYS[1]) else return 0 end",
                1,
                name,
                token,
            )

import asyncio
import signal


def run_service(coroutine):
    async def runner():
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, task.cancel)
            except NotImplementedError:
                pass  # asyncio.run handles Ctrl+C on Windows; containers use Linux.
        try:
            await coroutine
        except asyncio.CancelledError:
            pass

    asyncio.run(runner())

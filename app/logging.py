import logging


class PrivateExceptionFilter(logging.Filter):
    """Uvicorn re-logs exceptions even after a sanitized HTTP 500 response."""

    def filter(self, record: logging.LogRecord) -> bool:
        if "Traceback (most recent call last)" in record.getMessage():
            # ASGI lifespan failures arrive as an already formatted traceback.
            record.msg = "startup_traceback_redacted"
            record.args = ()
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        elif record.exc_info:
            error_type = record.exc_info[0].__name__ if record.exc_info[0] else "unknown"
            record.msg = "unhandled_server_error error_type=%s"
            record.args = (error_type,)
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        return True


def setup_logging(level: str = "INFO"):
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # HTTP URLs contain Telegram tokens. Never log request bodies/exception text.
    for name in ("httpx", "httpcore", "aiogram", "aiohttp", "sqlalchemy.engine", "uvicorn.access"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    for name in ("uvicorn.error", "asyncio"):
        logger = logging.getLogger(name)
        if not any(isinstance(f, PrivateExceptionFilter) for f in logger.filters):
            logger.addFilter(PrivateExceptionFilter())

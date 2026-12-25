FROM ghcr.io/astral-sh/uv:0.13.3 AS uv
FROM python:3.12-slim
COPY --from=uv /uv /usr/local/bin/uv
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 UV_COMPILE_BYTECODE=1 \
    PATH="/opt/autoreply/.venv/bin:$PATH"
WORKDIR /opt/autoreply
COPY pyproject.toml uv.lock README.md ./
COPY app ./app
RUN uv sync --frozen --no-dev --no-editable && useradd --uid 10001 --create-home app
COPY alembic.ini ./
COPY migrations ./migrations
USER 10001:10001
CMD ["uvicorn", "app.api:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

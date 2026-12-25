# Telegram-AI-Autoreply Development

Use Python 3.12+, [uv](https://docs.astral.sh/uv/), and Docker for the disposable PostgreSQL/Redis services.

```sh
uv sync --frozen --extra dev
docker compose -f docker-compose.test.yml up -d --wait
uv run ruff check app tests migrations
uv run ruff format --check --output-format concise app tests migrations
uv run pytest --cov=app --cov-report=term-missing
uv run python tests/check_migrations.py
docker compose -f docker-compose.test.yml down
```

The test configuration uses a separate database on port 55432 and Redis on port 56379. `tests/check_migrations.py` resets the configured **test database** before its migration round trip. Never point `TEST_DATABASE_URL` or `TEST_REDIS_URL` at application data.

Run the Docker lifecycle smoke separately:

```sh
uv run python tests/smoke.py
```

It creates an isolated Compose project with synthetic credentials and a fake Telegram/LLM server, checks the reply flow, restarts the application, and removes its own containers and volumes. It does not exercise real Telegram chats or establish the quality of a real model.

## Layout

| Path | Purpose |
| --- | --- |
| `app/bot.py`, `app/ui.py` | Telegram polling, owner controls and input states. |
| `app/api.py`, `app/client.py` | Protected API and bot-to-API client. |
| `app/events.py`, `app/policy.py` | Incoming events, identity checks and reply eligibility. |
| `app/worker.py`, `app/indicator.py` | Queue processing, generation, sending and loading sticker. |
| `app/context.py`, `app/llm.py` | Conversation context and OpenAI-compatible requests. |
| `app/importer.py`, `app/cli.py` | Streaming history import and administration commands. |
| `app/i18n.py`, `app/locales/`, `app/defaults.py` | Five interface languages and built-in prompts. |
| `migrations/`, `tests/` | Schema/data migrations and regression coverage. |

Keep `uv.lock` in Git and update it with dependency changes. GitHub Actions runs lint, formatting, tests, migration checks, Docker build and the isolated smoke workflow.

## Project Name

The public project and repository name is `Telegram-AI-Autoreply`. Existing package, Compose and export-format identifiers are compatibility details; changing them requires checking the lockfile, data volumes and consumers of exported history.

See [Architecture](ARCHITECTURE.md), [Recorded validation](VALIDATION.md), and [Manual acceptance](MANUAL_E2E.md) for implementation and verification details.

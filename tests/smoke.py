"""Build/start/probe/restart/cleanup a fully isolated Compose project. No real token required."""

import os
import secrets
import subprocess
import sys
from pathlib import Path

from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
folder = ROOT / ".local"
folder.mkdir(exist_ok=True)
env_file = folder / "smoke.env"
env_file.write_text(
    "\n".join(
        [
            "APP_ENV_FILE=.local/smoke.env",
            "BOT_TOKEN=123456:SMOKE_ONLY_NOT_REAL",
            "OWNER_TELEGRAM_ID=111",
            "INTERNAL_API_KEY=" + secrets.token_urlsafe(48),
            "ENCRYPTION_KEY=" + Fernet.generate_key().decode(),
            "POSTGRES_PASSWORD=" + secrets.token_hex(24),
            "POSTGRES_USER=autoreply",
            "POSTGRES_DB=autoreply",
            "POSTGRES_HOST=postgres",
            "REDIS_URL=redis://redis:6379/0",
            "API_URL=http://api:8000",
            "TELEGRAM_API_BASE=http://fake:8088",
            "LLM_BASE_URL=http://fake:8088/v1",
            "LLM_ALLOWED_ORIGINS=http://fake:8088",
            "LLM_MODEL=smoke-local-model",
            "LOG_LEVEL=INFO",
            "",
        ]
    ),
    encoding="utf-8",
)
base = [
    "docker",
    "compose",
    "--env-file",
    str(env_file),
    "-p",
    "autoreply-smoke",
    "-f",
    "docker-compose.yml",
    "-f",
    "tests/compose.smoke.yml",
]


def run(*args, **kw):
    subprocess.run(base + list(args), check=True, **kw)


try:
    run("up", "-d", "--build", "--wait", "--wait-timeout", "120")
    probe = (ROOT / "tests/smoke_probe.py").read_text(encoding="utf-8")
    run("exec", "-T", "api", "python", "-", input=probe, text=True, encoding="utf-8")
    run("restart", "api", "worker", "bot")
    run("up", "-d", "--wait", "--wait-timeout", "120")
    run("exec", "-T", "api", "python", "-", "--persist", input=probe, text=True, encoding="utf-8")
except Exception:
    run("logs", "--tail", "30", "api", "bot", "worker")
    raise
finally:
    if "--keep" not in sys.argv:
        run("down", "--volumes", "--remove-orphans")
        env_file.unlink(missing_ok=True)

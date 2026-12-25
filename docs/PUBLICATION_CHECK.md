# Telegram-AI-Autoreply — Publication Check

Recorded on **October 22, 2026**. This was a local packaging and installation check, not a live Telegram acceptance test. Results below are historical; rerun checks after changing code or dependencies.

## Changes Made

- Corrected `.gitignore` rules so tests, documentation, security policy and supporting Compose files are included in the repository.
- Changed `.dockerignore` to allow only Dockerfile inputs, application code and migrations, with additional exclusions for generated data and secrets.
- Checked first-installation instructions and added assertions for English defaults, disabled automatic replies and a 180-second manual pause to the isolated smoke probe.

## Recorded Results

| Check | Result |
| --- | --- |
| Publication candidates | Built a clean copy from non-ignored Git candidates; private configuration, deployment helpers, data and audit evidence were excluded. |
| Limited secret scan | No matches for the current deployment secrets, token-shaped strings or PEM private keys. Values were not printed. |
| Lint, formatting and tests | Passed; 226 tests, 82% application statement coverage. |
| Dependency lock and frozen install | Passed in the clean copy. |
| Docker build | Passed from the clean copy without cache. |
| Secret-generation command | Passed using the unmodified environment template; generated values were not retained in the report. |
| Builder context | 44 input files; no private `.env`, development environment, tests, docs, GitHub configuration or caches. |
| Installed package | All five translation catalogs present; pytest absent from the runtime image. |
| Migration round trip | Upgrade, schema check, downgrade, upgrade and schema check passed. |
| First launch and restart | Migrations succeeded; all application services and the fake server became healthy. Settings, history and the sent job survived restart. |
| End-to-end fake-service smoke | One reply to a message burst, four stored messages including the reply, owner menu available, another user denied. |
| Initial settings | English interface and built-in prompt, automatic replies off, `manual_pause_seconds=180`. |
| CI configuration | Local workflow and file checks passed. GitHub-hosted Actions was not executed. |

Temporary smoke projects were stopped and their disposable volumes removed. Production data and the private `.env` were not modified. No Git remote or commit history was available for the check; previous external copies were outside its scope.

## Repository Contents

Keep `pyproject.toml`, `uv.lock`, `.github/workflows/ci.yml`, `tests/`, `docs/`, `SECURITY.md` and the supporting Compose files in Git. The Dockerfile uses the frozen lockfile. GitHub configuration belongs in the repository even though it is not needed in the Docker builder context.

Keep deployment secrets, imports, exports, backups, local helpers, `DEPLOYED.md`, audit evidence, virtual environments and generated logs out of the public repository. Review publication candidates before pushing; an ignore file is not a security audit.

## First Real Launch

Provide your own Telegram bot token, numeric owner ID, generated secrets and reachable model server. Enable the bot's account-connection mode, connect it to your account, and grant reply permission only for the chats you intend to use. Then follow [Manual acceptance](MANUAL_E2E.md).

The recorded setup used Windows with Docker Desktop and Linux containers. Separate Linux/macOS host runs and real Telegram/model acceptance were not performed in this packaging check.

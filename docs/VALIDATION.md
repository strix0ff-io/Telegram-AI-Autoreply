# Telegram-AI-Autoreply — Recorded Validation

This file summarizes recorded checks, not a guarantee that the application is free of defects. The project was created by **GPT 6 Astra**; penetration testing and debugging also used **GPT 6 Astra (Ultra mode)**.

## Latest Recorded Audit: October 22, 2026

The security and quality review used synthetic data and isolated services. It did not use production conversations or the production database. The original working tree had no commit history; a SHA-256 source manifest was kept with the private audit evidence.

| Check | Recorded result |
| --- | --- |
| Existing test baseline | 162 passed. |
| New regressions against preserved original sources | 38 failed, 21 passed, reproducing defects before fixes. |
| Final test suite | 226 passed, no failures or skips; 58.96 seconds. |
| Application statement coverage | 82%; Docker subprocess execution measured separately. |
| Ruff lint and formatting | Passed. |
| Alembic upgrade/check/downgrade/upgrade/check | Passed against a disposable database. |
| Dependency audit | No known advisories reported after upgrading cryptography to 50.0.2. This is a dated result. |
| Bandit review | Two Low findings inspected: Redis wake-error suppression and random debounce. Neither was classified as a vulnerability in that review. |

Regression coverage includes owner/connection/contact isolation, prompt roles, request deadlines, response size and Unicode handling, import identity, model concurrency, late edits and deletions, retention during generation, uncertain sticker acknowledgements, single-use confirmations, stale model selection, update-ID epochs, bootstrap and startup cleanup.

Private detailed reports and evidence remain in the ignored `audit-reports/` directory. They are not part of the public documentation.

## Recorded Packaging Check: October 22, 2026

A separate publication check recorded 226 passing tests in 58.88 seconds, the same 82% statement coverage, a clean frozen dependency installation, a fresh Docker build, and a migration round trip.

The isolated Docker smoke exercised polling → API → PostgreSQL → worker → fake LLM → fake Telegram, including owner-menu access, rejection of another user, one reply to a message burst and persistence across restart. Package checks found all five language catalogs in the installed image. New-installation settings were English, automatic replies off and a 180-second manual pause.

See [Publication check](PUBLICATION_CHECK.md) for scope and [Development](DEVELOPMENT.md) to run the checks yourself.

## Earlier Milestones

| Date | Recorded result |
| --- | --- |
| October 20, 2026 | 98 passing tests, 72% statement coverage, migrations, Docker build and isolated restart smoke. |
| October 21, 2026 | 162 passing tests after five-language UI, localized default prompts and the 180-second default pause. |

These are historical snapshots. They are not fresh results from every later documentation edit.

## What These Checks Do Not Establish

Automated tests use real PostgreSQL/Redis with fake Telegram and controlled model responses. They do not establish how every Telegram client reports manual replies, how a specific model behaves, or whether a production account has the required permissions.

Real Telegram Business acceptance and model-level prompt-injection or hallucination checks remain separate. Earlier private deployment notes contain limited live diagnostics, which do not replace the [manual acceptance checklist](MANUAL_E2E.md). GitHub-hosted Actions was not run as part of the recorded local publication check.

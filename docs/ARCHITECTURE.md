# Telegram-AI-Autoreply Architecture

The bot polls Telegram and forwards Business events to a protected FastAPI service. PostgreSQL stores settings, history and queued replies. A worker builds conversation context, calls an OpenAI-compatible model server and sends the result through the matching Business connection. Redis holds temporary input states, wakeups and leases.

## Identity

Each installation accepts one numeric `OWNER_TELEGRAM_ID`. A conversation is identified by `(owner_id, business_connection_id, contact_id)`. Names are display labels; they never select an owner, contact or history.

Composite foreign keys keep connections and conversations under the same owner. Messages, quotes, summaries and jobs belong to a conversation UUID. A new connection ID does not silently inherit an older connection's history. Ambiguous authorship remains unknown and cannot trigger a reply.

## Events and Delivery

An incoming event records its receipt, message changes, conversation revision and job in one transaction. Update receipts and per-conversation message IDs provide separate deduplication checks. Deletion tombstones prevent late events from restoring deleted text. Message order follows Telegram timestamps and IDs.

State-changing operations lock Owner, Conversation and Job in that order. Workers claim jobs with `SKIP LOCKED`; fencing tokens and expiring leases prevent an old worker from committing a newer worker's job. Redis leases limit per-chat work and total model concurrency.

Generation runs outside the database transaction. Before sending, the worker checks settings, ownership, contact restrictions, revisions, pauses, the reply window and live connection permissions again. A durable send intent is recorded before contacting Telegram.

Telegram does not provide an application idempotency key for a message send. A lost acknowledgement therefore becomes `unknown` and is not automatically retried. The owner must inspect the chat. An authoritative flood-wait response can be deferred; an ambiguous send cannot safely be treated the same way.

The loading sticker is tracked separately from the final reply. A failed cleanup must not edit an earlier answer or resend the current one.

## Context and Memory

System rules, owner instructions, contact instructions and an explicitly shared profile are separate from untrusted messages and memory quotes. Incoming messages use the `user` role; outgoing messages use `assistant`. Sources retain numeric authorship and timestamps. A past AI answer is not treated as verified evidence.

The latest continuous message suffix is required. Remaining context can include pinned quotes, scoped PostgreSQL full-text results and extractive summaries. Token budgeting uses a conservative UTF-8 byte estimate rather than a model-specific tokenizer. No OCR, audio transcription or image understanding is implemented.

Profile sharing requires both global and contact-level permission. Unrelated conversations and deployment secrets are not loaded into the model request. The model has no tools. These limits reduce the data exposed to a model; they cannot guarantee truthful or instruction-following output.

## Providers

All presets use one OpenAI-compatible HTTP adapter. The deployment controls exact allowed origins. Requests validate and pin resolved addresses while preserving HTTP Host and TLS SNI. Redirects and environment proxies are disabled. Private addresses are intentionally supported for local servers; metadata, link-local and other unsafe address classes are blocked.

An allowed provider receives the selected context. The saved provider key is encrypted with Fernet and cleared when its origin changes. Conversation history itself is not encrypted by the application.

## Imports

The Desktop JSON importer matches numeric account and contact IDs. If account metadata is absent, it requires a verifiable message source from the owner before saving messages. It parses records in bounded batches, reports invalid or unknown authors, and skips existing message IDs on a repeated import. Historical imports do not overwrite newer live edits or deletions, trigger replies or open a new Telegram reply window.

## Languages and Defaults

The interface supports five languages, with English as the initial default. Language is stored in PostgreSQL, independently of expiring Redis input state. `owner_prompt_is_default` distinguishes built-in prompts from explicitly saved user text. Only built-in prompts follow a language change. New installations use a 180-second pause after a manual reply.

## Deployment Boundaries

The main Compose setup publishes no application, database or Redis ports. Application containers use a non-root user, a read-only filesystem, temporary writable storage and dropped capabilities. Migrations run as a separate one-shot service under a PostgreSQL advisory lock.

Default logs avoid conversation bodies, credentials and SQL parameter values. Host administrators, Telegram, backups and external model providers remain separate trust boundaries. See [Security](../SECURITY.md) and [Manual acceptance](MANUAL_E2E.md).

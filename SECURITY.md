# Security — Telegram-AI-Autoreply

## Reporting a Vulnerability

Use this repository's private vulnerability reporting feature if it is enabled. Otherwise, ask the maintainer for a private contact method before sharing technical details. Do not put tokens, private messages, exports, database backups or `.env` contents in a public issue.

Include the affected version, steps to reproduce the issue, its impact, and a small example using synthetic data.

## What to Expect

The entire project was created by **GPT 6 Astra**. Penetration testing and debugging also used **GPT 6 Astra (Ultra mode)**. Vulnerabilities and bugs may remain; this is not an independent security certification.

- Each installation authorizes one numeric Telegram owner ID. Names and usernames do not establish ownership.
- Conversation history is stored as plaintext in PostgreSQL. Fernet protects the saved LLM API key, not the whole database. Protect the host, volumes and backups.
- Telegram handles message delivery. The selected AI provider receives the conversation context needed to generate a reply. Host and Docker administrators can access deployment data.
- AI output can be wrong or reveal instructions visible to the model. Use approval mode for sensitive conversations, and avoid putting secrets in prompts or profiles.
- Only allow AI server origins you control or trust. Keep the internal API, PostgreSQL and Redis private; the default Compose setup does not publish their ports.
- Clearing history does not remove copies held by Telegram, your backups or an external provider.

## If a Secret Leaks

1. Revoke a compromised bot token through BotFather.
2. Replace a compromised `INTERNAL_API_KEY` and recreate the application services. Review saved settings, prompts and provider addresses.
3. If `ENCRYPTION_KEY` is exposed, rotate it and re-enter the LLM API key. Save the old key securely if you still need to read older encrypted backups; a new key cannot decrypt the old ciphertext.

See [Architecture](docs/ARCHITECTURE.md) for the trust boundaries and [Operations](docs/OPERATIONS.md) for backup instructions.

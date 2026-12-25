# Telegram-AI-Autoreply Operations

## Updating

Back up the database and `.env` first, then run:

```sh
git pull --ff-only
docker compose up -d --build --wait
docker compose ps
```

The `migrate` service applies database migrations before the application starts. It should exit successfully; the other five services should become healthy.

Use `docker compose stop` to stop the installation or `docker compose down` to remove containers while keeping volumes. **Do not use `down -v` to update: it deletes the data volumes.**

## Backups

Create a local `backups` directory first. These commands use the default database user and name; adjust them if you changed `.env`:

```sh
docker compose exec -T postgres pg_dump -U autoreply -d autoreply -Fc -f /tmp/history.dump
docker compose cp postgres:/tmp/history.dump backups/history.dump
docker compose exec -T postgres rm /tmp/history.dump
```

Store `.env`, especially `ENCRYPTION_KEY`, securely alongside the backup and application version. Backups contain private conversations. Keep an encrypted copy outside the host and test restoration in a separate installation.

To restore into a database whose contents you intend to replace:

```sh
docker compose stop bot worker api
docker compose cp backups/history.dump postgres:/tmp/history.dump
docker compose exec -T postgres pg_restore -U autoreply -d autoreply --clean --if-exists --no-owner /tmp/history.dump
docker compose exec -T postgres rm /tmp/history.dump
docker compose up -d --wait
```

Use a compatible application version and encryption key. This restore replaces the existing tables; it does not merge histories.

## Importing History

Export a private chat or your data from Telegram Desktop as **JSON**. In the bot, open the matching conversation, select **Import**, and upload the file. The upload limit through the bot is 19 MB.

Chats and authors are matched by numeric IDs. Use your own trusted export. Importing does not trigger replies, open Telegram's reply window, or prove that an outgoing message was written manually.

For larger files, use the protected CLI through the running API container:

```sh
docker compose exec api python -m app.cli conversations
docker compose cp history.json api:/tmp/history.json
docker compose exec api python -m app.cli inspect /tmp/history.json
docker compose exec api python -m app.cli import CONVERSATION_UUID /tmp/history.json
docker compose exec api rm /tmp/history.json
```

Use the conversation UUID returned by `conversations`, not the contact's Telegram ID. The server's default upload limit is 512 MiB. A partially completed import can be repeated; existing message IDs are skipped.

## Exporting History

The bot can send exports up to 45 MB. For larger exports:

```sh
docker compose exec api python -m app.cli export CONVERSATION_UUID /tmp/history.json
docker compose cp api:/tmp/history.json exports/history.json
docker compose exec api rm /tmp/history.json
```

Create `exports` first. The archive includes source and deletion metadata; it is not a Telegram Desktop export and cannot be fed back into the Desktop importer. Use a database backup for a full restore.

## Troubleshooting

```sh
docker compose ps
docker compose logs --tail 50 migrate api bot worker
```

| Problem | Check |
| --- | --- |
| No replies | Automatic replies, contact allowlist/blocklist, approval mode, manual pause, Telegram connection and reply permission. A new incoming message may be needed. |
| No chats listed | Connect the bot to your account and receive a new message in a permitted chat. Writing directly to the bot only opens its controls. |
| Cannot reach the model | API URL, exact allowed origin, model server listener, firewall and Docker connectivity. |
| A draft needs approval | Open **Replies and approvals** and review it before sending. |
| Delivery is unknown | Check the actual Telegram chat manually. Acknowledging it does not resend the reply. |
| Settings from `.env` seem ignored | Initial provider defaults do not overwrite settings already saved in PostgreSQL. |
| The loading sticker remains | Check deletion permission and connectivity. Cleanup retries do not resend the reply. |

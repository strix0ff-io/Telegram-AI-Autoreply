# Telegram-AI-Autoreply

Telegram-AI-Autoreply is a self-hosted Telegram bot that uses AI to reply on your behalf. Connect it to your account, choose which chats it can answer, and manage everything from the bot's menu.

Use a local model through LM Studio, Ollama, llama.cpp or vLLM, or connect another OpenAI-compatible server. Replies can be sent automatically, approved by you first, or generated without sending anything.

The bot supports **English, Chinese, French, Spanish and Russian**. You can switch languages at any time with `/language`.

> This bot is intended for one account owner per installation.

> **Disclaimer:** This entire project was created by **GPT 6 Astra** and may contain vulnerabilities and bugs. Penetration testing and debugging were also performed using **GPT 6 Astra (Ultra mode)**. These checks do not guarantee that the project is secure or bug-free. Use it at your own risk.

## Visual Showcase

| Main menu | AI provider and models |
| --- | --- |
| ![Main menu](images/01-main-menu.png) | ![AI provider and models](images/02-ai-provider.png) |

| Style and instructions | Language selection |
| --- | --- |
| ![Style and instructions](images/03-style-instructions.png) | ![Language selection](images/04-languages.png) |

## Getting Started

You need Docker with Compose, a Telegram account that can connect a bot, and a running AI server. Docker Desktop should use Linux containers. Python is not required on the host.

1. Clone the repository and copy the environment file.

   ```sh
   git clone https://github.com/strix0ff-io/Telegram-AI-Autoreply.git
   cd Telegram-AI-Autoreply
   ```

   ```sh
   cp .env.example .env   # Linux / macOS
   ```

   ```powershell
   Copy-Item .env.example .env   # Windows
   ```

2. Build the image and generate the application secrets.

   ```sh
   docker compose build api
   docker compose run --rm --no-deps api python -m app.cli secrets
   ```

   Copy the generated `INTERNAL_API_KEY`, `ENCRYPTION_KEY` and `POSTGRES_PASSWORD` into `.env`. Keep them private, and keep a safe copy of the encryption key.

3. Create a bot with [@BotFather](https://t.me/BotFather) and enable [Secretary Mode](https://core.telegram.org/bots/features#business-bots). Set `BOT_TOKEN` and your numeric `OWNER_TELEGRAM_ID` in `.env`.

   Start your AI server and set `LLM_BASE_URL` and `LLM_ALLOWED_ORIGINS`. For a server on your Docker host, the included defaults use `host.docker.internal:1234` for LM Studio and port `11434` for Ollama. The server must accept connections from Docker. See [Configuration](docs/CONFIGURATION.md) for other setups.

4. Start the bot.

   ```sh
   docker compose up -d --build --wait
   ```

5. Send `/start` to the bot from your owner account. Connect the bot to your account in Telegram's chat automation settings, select the chats it can access, and allow it to reply.

   Open **LLM providers**, select a model and test generation. Ask a contact to send a message to your account, then open **Conversations** and add that contact to the allowlist. Start with **Approve before sending**, and enable **Automatic replies** when you are ready.

New installations start in English, with automatic replies **off**, approval required, and access limited to the allowlist. After you reply manually, automatic replies pause for **180 seconds** by default. The built-in style prompt follows your selected language; your own prompt is left untouched.

## Notes

- The bot receives messages from chats Telegram allows it to access. It cannot download your entire account history; you can import a Telegram Desktop JSON export instead.
- Telegram's reply permissions and recent-message window still apply. An import does not open a new reply window.
- If delivery is uncertain, the bot asks you to check the chat rather than sending the same reply again automatically.
- Conversation history is stored in PostgreSQL. A remote AI provider receives the context sent to it. See [Security](SECURITY.md).

## More Information

[Configuration](docs/CONFIGURATION.md) · [Updates, backups and imports](docs/OPERATIONS.md) · [Development](docs/DEVELOPMENT.md) · [Security](SECURITY.md) · [License](LICENSE)

# TVA: Telegram Voice Agent

**English** | [Русский](README.ru.md)

**Your own AI agent in Telegram: send a voice message, and it does the work on your server.**

- 🎙️ "Check disk space and tell me if anything is wrong."
- 🛠️ "Clone my repo, run the tests and explain what fails."
- ⏰ "Every day at 8 send me a server summary."
- 📎 Send a screenshot or a PDF and ask about it.

It can ask for your approval before running commands, remembers what you tell it, and can switch between AI providers.

## Quick start

You need a Linux VPS with 2 GB RAM or more.

**1. Get two values in Telegram**
- A bot token: open `@BotFather`, send `/newbot`.
- Your numeric user ID: open `@userinfobot`.

**2. Install**

```bash
sudo apt-get update && sudo apt-get install -y git
git clone https://github.com/vionarion/tva.git
cd tva
sudo bash deploy.sh
```

The script installs Docker, asks for the token and ID, and starts the bot.

**3. Connect an AI provider**

- **Codex** (ChatGPT account, the default): `sudo docker compose exec agent codex login --device-auth`
- **Claude** (API key): add `ANTHROPIC_API_KEY=...` to `.env`, run `sudo docker compose up -d`, then choose Claude with `/provider`.

Now send your bot a voice message.

## Documentation

- [Setup and providers](docs/en/setup.md)
- [Commands and examples](docs/en/usage.md)
- [Settings](docs/en/configuration.md)
- [Self-updating install without Docker](docs/en/native.md)
- [Security](docs/en/security.md)
- [Architecture](docs/en/architecture.md)

## License

Source-available, not open source. Free for personal, educational and evaluation use; commercial use requires a paid license. See [LICENSE](LICENSE).

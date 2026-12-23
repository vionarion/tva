# Self-updating install without Docker

[Русский](../ru/native.md) | [Back](../../README.md)

In Docker the bot cannot see or restart its own code. Installed as a systemd service, you can ask it to change itself ("add a /weather command"): it edits the code, checks it, commits and restarts.

```bash
cd tva
sudo bash native/install.sh
```

The script creates an unprivileged user `claude` (set `BOT_USER` to change it), copies the project to its home, moves `.env`, `data/` and `workspace/`, stops the Docker container and installs the service. The only root commands the bot gets are a checked self-restart and a manual rollback.

**Rollback.** If a new version crashes 4 times in 5 minutes, the last healthy commit is restored, the broken state is saved in a `broken/<time>` branch and you get a message.

If the user already had sudo or Docker rights, check them with `sudo bash native/restrict-user.sh`, then add `--apply`.

Logs: `journalctl -u telegram-voice-agent -f`. Without Docker nothing separates the bot from the server, so keep `CONFIRM_COMMANDS=true`.

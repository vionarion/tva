# Security

[Русский](../ru/security.md) | [Back](../../README.md)

- Only IDs from `ALLOWED_USER_IDS` can use the bot.
- Keep the bot token secret.
- Keep `CONFIRM_COMMANDS=true` until you trust the agent. Not every provider asks in the same way, so test yours.
- The agent reads web pages and files, which may contain malicious instructions. Read commands before approving.

## Managing the host from Docker

The container can use `workspace/` but not the rest of the server. To let it manage the host, give it SSH access. This removes that boundary.

```bash
mkdir ssh && ssh-keygen -t ed25519 -f ssh/id_ed25519 -N ""
cat ssh/id_ed25519.pub >> ~/.ssh/authorized_keys
```

Uncomment the `./ssh:/root/.ssh:ro` line in `docker-compose.yml`, run `sudo docker compose up -d` and tell the agent: "to run commands on the host use `ssh myuser@host.docker.internal`".

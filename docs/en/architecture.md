# Architecture

[Русский](../ru/architecture.md) | [Back](../../README.md)

The bot is one Python process (`python -m agent_bot.bot`, run by Docker or systemd) that connects Telegram chats and forum topics to the AI provider you choose. Every chat keeps its own session, settings and schedule.

## Modules

```
agent_bot/
  bot.py              VoiceAgentBot: wiring, handler registration, one agent turn (run_turn)
  telegram_io.py      What a turn shows in Telegram: progress, files, approval buttons
  jobs.py             Running scheduled reminders, scripts and department agents
  lifecycle.py        Startup, graceful shutdown, resuming and self-restart
  constants.py        Shared limits
  handlers/
    commands.py       /start /new /stop /duty /bgreports and the command list
    settings.py       /provider /model /effort /fallback /account /voice /language
    logins.py         Account sign-in flows of the subscription providers
    usage_memory.py   /usage and /memory
    office.py         /todo /ideas /wishlist /schedule
    media.py          Voice notes, photos, files and plain text
    callbacks.py      Inline button taps
    topics.py         Forum topic keys
  agent.py            Which model and session a turn uses, memory, handoff, backup model
  providers.py        Provider registry
  backends/
    common.py         System prompts and shared helpers
    claude.py         Claude Agent SDK (also Z.ai, DeepSeek API and the backup model)
    codex.py          Codex app-server
    antigravity.py    Google Antigravity
    openrouter.py     OpenRouter REST API
    acp.py            Shared engine for ACP harnesses
    kimi.py, deepseek_harness.py, opencode.py, grok.py
  storage.py          JSON state and private topic databases
  history.py          Searchable conversation log
  schedule.py         office/schedule.db
  tools.py            The agent's own tools (memory, files, reminders, background tasks)
  usage.py            Usage log and Claude limits
  config.py, codex_backend.py, transcribe.py, tts.py
```

`VoiceAgentBot` is assembled from mixins, one per group above, so every handler shares the same `self`.

## Message flow

1. A handler checks that the sender is in `ALLOWED_USER_IDS` and works out the chat key (forum topics have their own).
2. `run_turn` queues turns per chat, records a pending marker so an interrupted turn can resume, and calls `Agent.handle`.
3. `Agent.handle` picks provider, model, session and memory, then runs the provider from the registry.
4. The backend reports progress and asks for approvals through `TelegramIO`.
5. The session is saved, the exchange goes to history, and the reply replaces the progress message.

Scheduled jobs use `Agent.handle_task`: a fresh session and `TaskIO`, without live progress. If the Claude limit is exhausted and a backup model is set, chat turns go to it until the limit resets.

## Private topics

Set `"private": true` for a topic under `topics` in `data/settings.json`. Its memory and history are then kept in `data/private/<topic>.db`, and other chats do not see them. This separates data between your chats; it is not a security boundary against an agent that has shell access.

## Adding a provider

1. Add its label, models and a `ProviderSpec` in `providers.py`.
2. Create `backends/<name>.py` with `run(...)` returning `(result, reply)`. For ACP, reuse `acp.run_acp_provider`.
3. Add availability detection in `agent.py`, and a sign-in command in `handlers/logins.py` if needed.
4. Run `tools/check.sh`.

## Tests

`pip install -r requirements.txt -r requirements-dev.txt` in `.venv`, then `tools/check.sh`. Tests need no network and no real keys. GitHub Actions runs the same on every push.

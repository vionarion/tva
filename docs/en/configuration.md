# Settings (`.env`)

[Русский](../ru/configuration.md) | [Back](../../README.md)

Apply changes with `sudo docker compose up -d`. A commented template is in [.env.example](../../.env.example).

| Variable | Default | Meaning |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | required | token from @BotFather |
| `ALLOWED_USER_IDS` | required | who may use the bot, comma-separated |
| `ANTHROPIC_API_KEY` | off | API key for the Claude provider |
| `AGENT_MODEL` | built in | default model per provider, comma-separated |
| `TASK_MODEL` | as in chat | model for scheduled and background jobs |
| `DEPARTMENT_MODELS` | off | model per scheduled department |
| `FAST_MODEL` | off | model for short standalone questions |
| `AGENT_EFFORT` | high | low, medium, high, xhigh, max |
| `FALLBACK_MODEL` | off | OpenRouter backup model for Claude limits |
| `WHISPER_MODEL` | small | local speech model: tiny to large-v3, turbo |
| `WHISPER_LANGUAGE` | auto | language hint, e.g. en, ru |
| `CONFIRM_COMMANDS` | true | approve each shell command with a button |
| `COMMAND_TIMEOUT` | 300 | seconds per command |
| `MAX_AGENT_STEPS` | 40 | model turns per message |
| `QUIET_HOURS` | off | quiet period, e.g. 23:00-08:00 |
| `TZ` | UTC | your timezone |
| `PERSONA_FILE` | off | a text file that replaces the built-in system prompt |
| `DISALLOWED_TOOLS` | off | Claude tools to switch off, comma-separated |

## Where data lives

- `data/`: sign-ins, sessions, memory, history, usage and speech models. Back it up and keep it private.
- `workspace/`: the agent's working folder. `AGENTS.md` (Codex) and `CLAUDE.md` (Claude) there hold your standing instructions.

# Telegram Voice Agent

Talk to your own AI agent through Telegram voice notes, 24/7.

```
🎙️ Telegram voice note (or text, photo, file)
   → local Whisper (on your server, free, private) turns it into text
   → the selected subscription-backed agent (Codex or Claude Code; Kimi Code and DeepSeek Harness optional) reasons and uses tools:
        • shell, files, web: run commands, write and run code, manage repos and files
        • send_file: sends you files it created (reports, scripts, logs, archives)
        • remember / forget: long-term memory that survives restarts
        • reminders: "remind me at 9", or "every morning check the server and tell me"
        • a schedule of departments: scripts and background agents on cron, in SQLite
   → a live "Working…" message shows each step, then turns into the answer
```

## 1. Get your keys (5 minutes)

1. **Telegram bot token**: in Telegram, open **@BotFather**, send `/newbot`, follow the steps and copy the token.
2. **Your Telegram user ID**: open **@userinfobot** and copy your numeric ID. You can also start the bot without it; the bot replies to `/start` with your ID.
3. **ChatGPT sign-in for Codex**: the bot uses Codex app-server and stores its sign-in in `data/codex/`. After deployment, run `docker compose exec agent codex login --device-auth` and follow the sign-in link and code.
4. **Claude subscription token (optional)**: for Claude Code as a provider, install Claude Code on any computer with a browser (`npm install -g @anthropic-ai/claude-code`), run `claude setup-token` and put the printed token (`sk-ant-oat01-…`) in `.env` as `CLAUDE_CODE_OAUTH_TOKEN`. The bot runs the Claude Code bundled with the Agent SDK, so requests count against your subscription's 5-hour and weekly limits instead of being billed per token. Don't put an `ANTHROPIC_API_KEY` next to the token: Claude Code would prefer the key and bill the API (the bot drops the key if both are set). Claude conversations are stored separately from Codex.
5. **OpenRouter (optional paid backup)**: OpenRouter appears in `/provider` when `OPENROUTER_API_KEY` is configured. It is selected manually, uses its own conversation history, and never fails over automatically. Requests spend the configured OpenRouter balance; recurring and background jobs stay on Codex. The default model is DeepSeek V4.1 Flash 1017. Separately, while Claude is selected and its subscription limit is out, the same key runs an automatic backup model (`FALLBACK_MODEL`, `/fallback`).
6. **Kimi Code (optional)**: installed from the official checksum-verified release. `/kimi_login` starts the Kimi Code subscription's device-code OAuth flow; no API key is passed to Kimi. Disable Extra Usage in the Kimi account before using it if you want requests to stop at the subscription quota instead of spending additional balance.

Google Antigravity is offered in /provider when installed, at the user's own risk: its personal-account geography excludes Russia, and Google's FAQ says third-party app integrations with consumer Antigravity are unsupported.

Codex runs through your ChatGPT account; no OpenAI API key is stored in the bot's `.env`. Keep `ALLOWED_USER_IDS` limited to people you trust, because the bot can run approved shell commands on the host.

## 2. Install on your VPS

Any Linux VPS with **2 GB RAM or more** works (Hetzner, DigitalOcean, etc.).

SSH into the VPS, then:

```bash
# The repo is private: log in to GitHub once (choose HTTPS, then "Login with a web browser")
sudo apt-get update && sudo apt-get install -y git gh
gh auth login

gh repo clone vionarion/telegram-voice-agent-share Claude_Agents
cd Claude_Agents/telegram-voice-agent
sudo bash deploy.sh        # installs Docker, asks for Telegram settings, builds and starts the bot
```

`deploy.sh` saves Telegram settings to `.env`, which is never committed. It adds swap on small VPSs, then starts the bot with `restart: unless-stopped`. Complete ChatGPT sign-in with the command printed at the end; credentials are stored on the mounted `data/` volume.

Then send the bot a voice note. Follow the logs with `docker compose logs -f`. The first start downloads the Whisper model, about 500 MB for "small".

Update it later with `git pull && sudo docker compose up -d --build`. Stop it with `sudo docker compose down`.

## 3. Using it

| You send | What happens |
|---|---|
| Voice note / audio / video note | Transcribed locally. You see `🎙️ <text>`, then the agent acts on it |
| Text message | Same, without transcription |
| Photo / file / album (with optional caption) | Saved to `workspace/inbox/`. Images are also passed to the agent directly, e.g. a screenshot of an error; PDFs go in as text (scans as pages for Claude) |
| `/stop` | Stops the running task, kills its command, and drops queued messages |
| `/new` | Starts a fresh conversation. Long-term memory is kept |
| `/provider` | Switch between configured providers; conversations stay separate |
| `/kimi_login` | Connect a Kimi Code subscription through a one-time device login |
| `/model` | Choose a model for the selected provider (for Claude: Opus 5.5, Sonnet 5 or Haiku 4.5) |
| `/effort` | Choose low … max. Lower is faster |
| `/fallback` | Backup model on OpenRouter while the Claude subscription limit is out |
| `/usage` | Request and token counts for today, 7 and 30 days; with Claude also the subscription limits |
| `/memory` | Shows what it remembers about you |
| `/schedule` | Lists reminders and scheduled jobs with their last run |

While it works, you see one **⏳ Working…** message listing its steps (`💭` what it's thinking about, `🖥` commands, `📤` files). When it's done, that message is replaced by the answer. Messages you send while it's busy are queued and handled in order.

Example voice commands:
- "Remember that my server's main project lives in /workspace/shop."
- "Clone github.com/me/repo, run the tests and tell me what fails."
- "Remind me tomorrow at 9 to call the bank."
- "Every day at 8am check disk space and memory and send me a summary." (scheduled agent task)

When **CONFIRM_COMMANDS=true** (the default), every shell command arrives as a message with **✅ Run / ❌ Deny** buttons. Set it to `false` if you want the agent to work without asking. It then just shows each command as it runs.

## Settings (`.env`)

| Variable | Default | Notes |
|---|---|---|
| `WHISPER_MODEL` | `small` | `tiny`/`base` are faster with less RAM. `medium`, `large-v3` and `turbo` are more accurate but need more RAM/CPU (a GPU is used automatically if present) |
| `WHISPER_LANGUAGE` | auto | e.g. `es`, `en`, `pt`. Setting it improves accuracy if you always speak one language |
| `AGENT_MODEL` | `gpt-6-luna,claude-opus-5-5` | Default model per provider. This and the other model settings take one Codex and/or one Claude model, comma-separated |
| `FAST_MODEL` | off | Short standalone questions go to this model, e.g. `claude-haiku-4-5-20251001`; replies are marked ⚡ |
| `TASK_MODEL` | same as the chat | Model for scheduled department agents and background tasks, e.g. `gpt-5.6-terra,claude-sonnet-5` |
| `DEPARTMENT_MODELS` | off | Per-department override, e.g. `content=claude-haiku-4-5-20251001,content=gpt-5.6-luna` |
| `FALLBACK_MODEL` + `OPENROUTER_API_KEY` | off | Backup model on OpenRouter (e.g. `deepseek/deepseek-v4.1-flash-1017`; `/fallback` switches to DeepSeek, Haiku, Sonnet or Opus) used while the Claude subscription limit is exhausted. Non-Anthropic models run in a restricted mode: replies marked 🔄, shell commands need approval, no changes to the bot, background jobs wait. Claude takes over again when the limit resets |
| `AGENT_EFFORT` | `high` | `low`/`medium` are faster; `xhigh`/`max` are for hard tasks |
| `CONFIRM_COMMANDS` | `true` | Approve/deny buttons before each shell command |
| `COMMAND_TIMEOUT` | `300` | Max seconds for a single shell command |
| `MAX_AGENT_STEPS` | `40` | Max model turns per message |
| `TZ` | `UTC` | Your timezone, used for reminders |

## Where things live

- `./data/`: Codex authentication in `codex/`, Codex threads in `sessions.json`, and other provider sessions in `provider_sessions.json`; OpenRouter chat history is stored separately. Also includes `memory.json`, `settings.json` (`/provider`, `/model` and `/effort`), `usage.jsonl` and the Whisper model cache. Claude Code sessions live in `claude/` (`CLAUDE_CONFIG_DIR`); Kimi Code uses its Linux-user login. Also `rate_limits.json` (Claude limits) and `fallback.json` (backup mode). Back this up.
- `./workspace/`: the agent's working folder (repos, scripts, files it creates).
- `./workspace/office/schedule.db`: the schedule in SQLite: reminders, background department agents (an instruction in `office/departments/<name>/INSTRUCTIONS.md`, run in their own Codex thread or Claude session) and scripts, plus a history of their runs. The bot polls it, so edits apply without a restart. Manage it in Telegram, or with `python -m agent_bot.schedule list|add|rm|enable|disable|runs`. Old `reminders.json` files are imported on start.

- `./workspace/AGENTS.md` (optional): standing instructions Codex reads for the workspace. Skills go in `./workspace/.agents/skills/`.
- `./workspace/CLAUDE.md` (optional): the same for Claude Code; `./workspace/.claude/` (skills, settings) works too.

Codex stores each chat as a persistent thread. A Claude conversation starts afresh after 3 idle hours or when its context is 60% full (the latest messages are carried over). Use `/new` whenever you switch topics; long-term memory is kept.

## Running natively so it can improve itself (optional)

In Docker the bot cannot see or restart its own code. Installed natively as a systemd service, you can ask it in Telegram to change itself ("add a /weather command"), and it edits its code, checks it, commits and restarts.

```bash
cd Claude_Agents
sudo bash telegram-voice-agent/native/install.sh
```

The script:
- creates the user `claude` (set `BOT_USER` for another name) and copies the repository to its home;
- moves over `.env`, `data/` and `workspace/` from the Docker install, then stops the Docker container;
- installs the `telegram-voice-agent` service and writes the self-update steps to `workspace/AGENTS.md`.

The bot runs as that user, not root. Its root permissions are limited to a checked self-restart and a manual rollback. To return to the previous commit, ask the bot to roll back; it saves the current commit in a `manual-rollback/<time>` branch before resetting and restarting.

If that user already existed with sudo or docker rights, `install.sh` lists them. Remove them with `sudo bash telegram-voice-agent/native/restrict-user.sh` (report only), then the same with `--apply`. It takes the user out of the sudo/admin/wheel/docker/lxd/disk groups and disables its rules in `/etc/sudoers.d` (backups go to `/root/sudoers-backup-*`). It warns about cron jobs of that user that use sudo or docker, and refuses to apply if nobody else could become root afterwards.

If a new version crashes 4 times within 5 minutes, systemd rolls the repository back to the last commit that ran healthy for a minute. The broken state is saved in a `broken/<time>` git branch, and you get a Telegram message. If the old version crashes too (a bad token, no network), it stops and tells you instead of looping.

Logs: `journalctl -u telegram-voice-agent -f`. Without Docker there is no wall between the bot and the server, so keep `CONFIRM_COMMANDS=true` until you trust it.

## Managing the host server (optional)

The agent runs **inside a Docker container**. It can fully use `./workspace` but cannot touch the rest of your server. That is a good safety boundary. To let it manage the host itself (services, other containers, nginx…), give it SSH access:

```bash
mkdir ssh && ssh-keygen -t ed25519 -f ssh/id_ed25519 -N ""
cat ssh/id_ed25519.pub >> ~/.ssh/authorized_keys     # on the host, for the user it should act as
```

Uncomment the `./ssh:/root/.ssh:ro` line in `docker-compose.yml`, run `docker compose up -d`, and tell the agent:
*"Remember: to run commands on the host use `ssh -o StrictHostKeyChecking=accept-new myuser@host.docker.internal`."*

## Security notes

- Only the Telegram user IDs in `ALLOWED_USER_IDS` can use the bot. Everyone else is rejected.
- Never share your bot token. Anyone with it could impersonate the bot, though they still couldn't issue commands unless they also controlled an allowed account.
- Keep `CONFIRM_COMMANDS=true` at least until you trust how the agent works, especially if you enable host SSH.

## Code layout

```
agent_bot/
  bot.py         Telegram handlers, approval buttons, reminder scheduling (entry point)
  agent.py       runs the selected provider (Codex app-server, Claude Code via the Agent SDK, …), system prompt, per-chat sessions
  tools.py       send_file, memory and reminder tools (Codex dynamic tools / Claude MCP server)
  usage.py       usage log and Claude subscription limit status
  transcribe.py  local faster-whisper speech-to-text
  storage.py     JSON persistence in ./data
  config.py      environment settings
native/          systemd install (install.sh), self-restart and rollback scripts
```

## License

Source-available. Free for personal, educational and evaluation use;
commercial use requires a paid license from the author. See [LICENSE](LICENSE).

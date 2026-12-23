# Setup and providers

[Русский](../ru/setup.md) | [Back](../../README.md)

`deploy.sh` saves your Telegram settings to `.env` (never committed), adds swap on small servers and starts the bot with automatic restart.

## Providers

Choose with `/provider`. Each provider keeps its own conversation history.

| Provider | How to connect | Billing |
|---|---|---|
| Codex (default) | `codex login --device-auth` inside the container | your ChatGPT plan |
| Claude | `ANTHROPIC_API_KEY` in `.env` | per token |
| OpenRouter | `OPENROUTER_API_KEY` | prepaid balance, selected manually |
| Z.ai GLM | `ZAI_API_KEY` | Z.ai coding plan |
| DeepSeek API | `DEEPSEEK_API_KEY` | per token |

Kimi Code, DeepSeek Harness, OpenCode, Grok Build and Google Antigravity appear in `/provider` only if their tools are installed on the host. The Docker image does not include them.

### About Claude subscriptions

The code also accepts `CLAUDE_CODE_OAUTH_TOKEN`. Anthropic restricts the use of Claude subscription credentials in third-party applications, so read the [current rules](https://code.claude.com/docs/en/legal-and-compliance) first. You use it at your own risk; an API key is the supported way.

## Update and stop

```bash
git pull && sudo docker compose up -d --build   # update
sudo docker compose logs -f                     # logs
sudo docker compose down                        # stop
```

## Speech

Speech is recognised locally with Whisper; the first voice message needs a model of about 500 MB for `small`. Set `GROQ_API_KEY` to use Groq's hosted Whisper instead (audio then leaves your server; the local model is the backup).

Spoken replies (`/voice`) use local Piper voices. Put `en_US-lessac-medium` and `ru_RU-irina-medium` (`.onnx` and `.onnx.json`) into `data/tts-voices/`.

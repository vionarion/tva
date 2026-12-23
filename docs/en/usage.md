# Commands and examples

[Русский](../ru/usage.md) | [Back](../../README.md)

Send voice, audio, video notes, text, photos, files or albums. Files are saved to `workspace/inbox/`. While the agent works, one "Working…" message shows each step and then turns into the answer. Messages sent meanwhile are queued.

| Command | What it does |
|---|---|
| `/new` | start a fresh conversation (long-term memory stays) |
| `/stop` | stop the current task |
| `/provider`, `/model`, `/effort` | choose the AI, the model and how hard it thinks |
| `/account` | switch between two Claude accounts |
| `/fallback` | OpenRouter backup model when the Claude limit is out |
| `/language`, `/voice` | reply language (en/ru), spoken replies |
| `/usage` | requests and tokens |
| `/memory` | what the bot remembers |
| `/schedule` | reminders and scheduled jobs |
| `/duty`, `/bgreports` | choose the topic for scheduled and background reports |
| `/todo`, `/ideas`, `/wishlist` | your notes kept in `workspace/office/` |

## Examples

- "Remember that my main project is in /workspace/shop."
- "Run the tests and tell me what fails."
- "Remind me tomorrow at 9 to call the bank."
- "Every day at 8 check disk and memory and send me a summary."

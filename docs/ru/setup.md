# Установка и нейросети

[English](../en/setup.md) | [Назад](../../README.ru.md)

`deploy.sh` сохраняет настройки Telegram в `.env` (в git не попадает), добавляет swap на маленьких серверах и запускает бота с автоперезапуском.

## Нейросети

Выбор командой `/provider`. История разговора у каждой своя.

| Нейросеть | Как подключить | Оплата |
|---|---|---|
| Codex (по умолчанию) | `codex login --device-auth` внутри контейнера | ваш тариф ChatGPT |
| Claude | `ANTHROPIC_API_KEY` в `.env` | за токены |
| OpenRouter | `OPENROUTER_API_KEY` | с баланса, только при ручном выборе |
| Z.ai GLM | `ZAI_API_KEY` | тариф Z.ai для кода |
| DeepSeek API | `DEEPSEEK_API_KEY` | за токены |

Kimi Code, DeepSeek Harness, OpenCode, Grok Build и Google Antigravity появляются в `/provider`, только если их программы установлены на сервере. В образ Docker они не входят.

### О подписке Claude

Код принимает и `CLAUDE_CODE_OAUTH_TOKEN`. Anthropic ограничивает использование подписки Claude в сторонних приложениях, поэтому сначала прочитайте [действующие правила](https://code.claude.com/docs/en/legal-and-compliance). Используете на свой риск; поддерживаемый способ — API-ключ.

## Обновление и остановка

```bash
git pull && sudo docker compose up -d --build   # обновить
sudo docker compose logs -f                     # логи
sudo docker compose down                        # остановить
```

## Голос

Речь распознаётся локально через Whisper; для первого голосового скачивается модель (около 500 МБ для `small`). С `GROQ_API_KEY` распознаёт облачный Whisper от Groq (тогда звук уходит с сервера, локальная модель остаётся запасной).

Голосовые ответы (`/voice`) используют локальные голоса Piper. Положите `en_US-lessac-medium` и `ru_RU-irina-medium` (`.onnx` и `.onnx.json`) в `data/tts-voices/`.

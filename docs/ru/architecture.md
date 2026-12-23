# Как устроен бот

[English](../en/architecture.md) | [Назад](../../README.ru.md)

Бот это один процесс Python (`python -m agent_bot.bot`, запускается через Docker или systemd). Он связывает чаты и темы Telegram с выбранной нейросетью. У каждого чата своя сессия, настройки и расписание.

## Модули

```
agent_bot/
  bot.py              VoiceAgentBot: сборка, регистрация обработчиков, один ход агента (run_turn)
  telegram_io.py      Что видно в Telegram во время хода: прогресс, файлы, кнопки подтверждения
  jobs.py             Запуск напоминаний, скриптов и отделов по расписанию
  lifecycle.py        Запуск, мягкая остановка, продолжение прерванного, самоперезапуск
  constants.py        Общие ограничения
  handlers/
    commands.py       /start /new /stop /duty /bgreports и список команд
    settings.py       /provider /model /effort /fallback /account /voice /language
    logins.py         Вход в аккаунты подписочных провайдеров
    usage_memory.py   /usage и /memory
    office.py         /todo /ideas /wishlist /schedule
    media.py          Голосовые, фото, файлы и текст
    callbacks.py      Нажатия кнопок
    topics.py         Ключи тем форума
  agent.py            Какая модель и сессия у хода, память, передача контекста, запасная модель
  providers.py        Реестр провайдеров
  backends/
    common.py         Системные промпты и общие помощники
    claude.py         Claude Agent SDK (а также Z.ai, DeepSeek API и запасная модель)
    codex.py          Codex app-server
    antigravity.py    Google Antigravity
    openrouter.py     REST API OpenRouter
    acp.py            Общий движок для ACP-провайдеров
    kimi.py, deepseek_harness.py, opencode.py, grok.py
  storage.py          Состояние в JSON и базы личных тем
  history.py          Журнал разговоров с поиском
  schedule.py         office/schedule.db
  tools.py            Собственные инструменты агента (память, файлы, напоминания, фоновые задачи)
  usage.py            Учёт расхода и лимиты Claude
  config.py, codex_backend.py, transcribe.py, tts.py
```

`VoiceAgentBot` собран из примесей (mixins), по одной на группу выше, поэтому у всех обработчиков общий `self`.

## Путь сообщения

1. Обработчик проверяет, что отправитель есть в `ALLOWED_USER_IDS`, и определяет ключ чата (у тем форума он свой).
2. `run_turn` ставит ходы одного чата в очередь, отмечает незавершённый ход, чтобы его можно было продолжить, и вызывает `Agent.handle`.
3. `Agent.handle` выбирает провайдера, модель, сессию и память и запускает провайдера из реестра.
4. Бэкенд сообщает о прогрессе и просит подтверждения через `TelegramIO`.
5. Сессия сохраняется, обмен попадает в историю, ответ заменяет сообщение о прогрессе.

Задачи по расписанию идут через `Agent.handle_task`: новая сессия и `TaskIO`, без прогресса на экране. Если лимит Claude исчерпан и задана запасная модель, до его сброса сообщения в чате обрабатывает она.

## Личные темы

Поставьте теме `"private": true` в разделе `topics` файла `data/settings.json`. Тогда её память и история хранятся в `data/private/<тема>.db`, и другие чаты их не видят. Это разделяет данные между вашими чатами, но не защищает от агента с доступом к командной строке.

## Как добавить провайдера

1. Добавьте название, модели и `ProviderSpec` в `providers.py`.
2. Создайте `backends/<имя>.py` с функцией `run(...)`, которая возвращает `(result, reply)`. Для ACP используйте `acp.run_acp_provider`.
3. Добавьте в `agent.py` проверку доступности, а при необходимости команду входа в `handlers/logins.py`.
4. Запустите `tools/check.sh`.

## Тесты

Установите в `.venv` пакеты `pip install -r requirements.txt -r requirements-dev.txt` и запустите `tools/check.sh`. Тестам не нужны сеть и настоящие ключи. GitHub Actions выполняет то же самое при каждой отправке.

# Публичный Telegram-бот Виаполя

Из каталога сервиса выполните `uv run --locked python main.py` при работающем API Виаполя. Нужны собственные переменные окружения `VIAPOL_PUBLIC_BOT_TOKEN` для Telegram и `VIAPOL_PUBLIC_SERVICE_TOKEN` для API. Удостоверение этого сервиса также задаётся оператором на стороне API.

Адрес API по умолчанию берётся из `config/bootstrap.toml`. Параметры раздела `[bootstrap]` можно переопределить файлом `config/bootstrap.local.toml`, а адрес также переменной `VIAPOL_API_URL`. Управляемые параметры Telegram бот получает через API при старте. Для HTTP-стенда используется long polling. Остановить процесс можно сигналом SIGTERM или Ctrl+C.

# WB Chat CRM

Чаты, вопросы, отзывы и возвраты Wildberries. FastAPI, SQLite, JavaScript.

## Локальный запуск

Нужен Python 3.13. На Windows из корня проекта запустите `.\run_windows.bat`. Скрипт создаст `.venv`, установит зависимости и скопирует [образец настроек](.env.example), если нет `.env`.

В Linux и macOS запустите деморежим из корня свежей копии проекта.

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
APP_MODE=demo .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8810
```

[Чаты](http://127.0.0.1:8810/) · [Рабочая область](http://127.0.0.1:8810/workspace)

В деморежиме токены WB не нужны. Переменные окружения имеют приоритет над `.env`.

## Тесты

Установите зависимости из `requirements-dev.txt` и Chromium (`python -m playwright install chromium`). Запустите `python -m pytest -q`. Для тестов `*.cjs` нужен Node.js.

[Сборка и установка на сервер](deploy/README.md)

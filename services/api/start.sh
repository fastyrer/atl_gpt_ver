#!/usr/bin/env sh
set -e

# Прогоняем миграции
alembic upgrade head

# Запускаем API
exec uvicorn app.main:app --host 0.0.0.0 --port 8000
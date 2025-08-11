#!/bin/bash

if [ -z "$1" ]; then
  echo "Использование: $0 {local|prod}"
  exit 1
fi

if [ "$1" == "local" ]; then
  cp .env.local .env
  echo "✅ Переключено на ЛОКАЛКУ (polling)"
  
  TOKEN=$(grep BOT_TOKEN .env | cut -d '=' -f2)
  echo "Удаляем webhook..."
  curl -s -X POST "https://api.telegram.org/bot${TOKEN}/deleteWebhook" > /dev/null && echo "📡 Webhook удалён"

  docker compose -f docker-compose.local.yml build --no-cache bot
  docker compose -f docker-compose.local.yml up -d bot
  docker compose -f docker-compose.local.yml logs -f bot

elif [ "$1" == "prod" ]; then
  cp .env.prod .env
  echo "✅ Переключено на ПРОД (webhook)"
  
  TOKEN=$(grep BOT_TOKEN .env | cut -d '=' -f2)
  URL=$(grep WEBHOOK_URL .env | cut -d '=' -f2)
  SECRET=$(grep WEBHOOK_SECRET .env | cut -d '=' -f2)
  
  echo "🌀 Перезапускаем nginx..."
  docker compose restart nginx

  echo "📡 Устанавливаем webhook..."
  curl -s -X POST "https://api.telegram.org/bot${TOKEN}/setWebhook" \
       -H "Content-Type: application/json" \
       -d "{\"url\":\"${URL}\",\"secret_token\":\"${SECRET}\",\"drop_pending_updates\":true}" > /dev/null && echo "Webhook установлен"

  docker compose build --no-cache bot
  docker compose up -d bot
  docker compose logs -f bot

else
  echo "❌ Неизвестный режим: $1"
  exit 1
fi
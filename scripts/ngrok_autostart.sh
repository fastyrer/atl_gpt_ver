
#!/usr/bin/env bash
set -euo pipefail

# Порт, на котором nginx слушает запросы из docker-compose
NGROK_PORT=80

echo "🚀 Запускаем ngrok…"

# Убиваем старые процессы ngrok, если они есть
pkill -f "ngrok" || true

# Запускаем новый туннель в фоне
ngrok http ${NGROK_PORT} > /dev/null &

# Ждём старт ngrok
sleep 2

# Получаем публичный HTTPS-URL через API ngrok
NGROK_URL=$(curl -s http://127.0.0.1:4040/api/tunnels \
  | grep -o '"public_url":"https:[^"]*' \
  | sed 's/"public_url":"//g' \
  | head -n 1)

if [[ -z "$NGROK_URL" ]]; then
  echo "❌ Ошибка: ngrok не запустился или не удалось получить URL"
  exit 1
fi

echo "✅ Найден адрес ngrok: $NGROK_URL"

# Обновляем переменные DOMAIN и WEBHOOK_URL в .env (macOS-friendly sed)
echo "📦 Обновляем .env..."
sed -i '' -E "s|^DOMAIN=.*|DOMAIN=$(echo $NGROK_URL | sed 's~https://~~')|" .env
sed -i '' -E "s|^WEBHOOK_URL=.*|WEBHOOK_URL=${NGROK_URL}/bot/webhook|" .env

# Пересоздаём контейнеры nginx и bot с обновлённым .env
echo "🔄 Пересоздаём nginx и bot..."
docker compose stop nginx bot
docker compose rm -f nginx bot
docker compose up -d nginx bot

# Ставим вебхук в Telegram
echo "🔗 Устанавливаем вебхук в Telegram..."
source .env
curl -s -X POST "https://api.telegram.org/bot$BOT_TOKEN/setWebhook" \
  -H "Content-Type: application/json" \
  -d "{\"url\":\"$WEBHOOK_URL\",\"secret_token\":\"$WEBHOOK_SECRET\",\"drop_pending_updates\":true}" \
  | jq .

# Проверяем состояние вебхука
echo "ℹ️ Текущий вебхук Telegram:"
curl -s "https://api.telegram.org/bot$BOT_TOKEN/getWebhookInfo" | jq .

echo "🎉 Готово! Бот и API доступны по адресу: $NGROK_URL"

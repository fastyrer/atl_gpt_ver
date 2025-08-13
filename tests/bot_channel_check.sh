#!/usr/bin/env bash
set -euo pipefail

for c in curl jq; do command -v "$c" >/dev/null || { echo "Missing $c"; exit 1; }; done

# Настрой:
#   export BOT_TOKEN=... (или: export BOT_TOKEN="$(grep -E '^BOT_TOKEN=' .env | cut -d= -f2)")
#   export TEST_CHANNEL_ID=-1002624479115
BOT_TOKEN="${BOT_TOKEN:-}"
TEST_CHANNEL_ID="${TEST_CHANNEL_ID:-}"

if [[ -z "$BOT_TOKEN" || -z "$TEST_CHANNEL_ID" ]]; then
  echo "Set BOT_TOKEN and TEST_CHANNEL_ID"; exit 1
fi

echo "Sending test message to channel $TEST_CHANNEL_ID..."
RESP=$(curl -sS -X POST "https://api.telegram.org/bot${BOT_TOKEN}/sendMessage" \
  -d "chat_id=${TEST_CHANNEL_ID}" \
  --data-urlencode "text=[TEST] Atlant channel check $(date)")
echo "$RESP" | jq .

OK=$(echo "$RESP" | jq -r '.ok')
if [[ "$OK" != "true" ]]; then
  echo "FAIL: sendMessage failed"; exit 1
fi

MID=$(echo "$RESP" | jq -r '.result.message_id')
echo "Delete test message (message_id=$MID)..."
RESP2=$(curl -sS -X POST "https://api.telegram.org/bot${BOT_TOKEN}/deleteMessage" \
  -d "chat_id=${TEST_CHANNEL_ID}" -d "message_id=${MID}")
echo "$RESP2" | jq .

echo "Channel check passed ✅"
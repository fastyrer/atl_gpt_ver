#!/usr/bin/env bash
set -euo pipefail
DOMAIN="${DOMAIN:-atlantbottg.ru}"

echo "Issuing certificate for $DOMAIN..."
docker compose run --rm certbot certonly \
  --webroot -w /var/www/certbot \
  -d "$DOMAIN" --agree-tos -m admin@"$DOMAIN" --no-eff-email

echo "Restarting nginx..."
docker compose restart nginx
echo "Done."
COMPOSE_FILE ?= docker-compose.local.yml

up:
	docker compose -f $(COMPOSE_FILE) up -d

down:
	docker compose -f $(COMPOSE_FILE) down --remove-orphans

restart-bot:
	docker compose -f $(COMPOSE_FILE) restart bot

logs-bot:
	docker compose -f $(COMPOSE_FILE) logs -f bot

smoke:
	./tests/smoke.sh

channel-check:
	./tests/bot_channel_check.sh
	
full-check:
	@echo "Restarting API..."
	docker compose -f $(COMPOSE_FILE) restart api
	@echo "Waiting for API..."
	@until curl -fsS http://localhost:8000/api/health >/dev/null; do sleep 1; done
	@echo "API OK"
	./tests/smoke.sh
	./tests/bot_channel_check.sh

health:
	@curl -sS http://localhost:8000/api/health | jq .

deps:
	@which jq >/dev/null || echo "Install jq: brew install jq (macOS) / sudo apt-get install jq (Ubuntu)"
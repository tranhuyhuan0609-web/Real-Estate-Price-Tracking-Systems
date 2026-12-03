# Requires uv (https://docs.astral.sh/uv/). Run from the repository root.
RUN := uv run --frozen
COMPOSE := docker compose --env-file .env -f docker/docker-compose.yml
SRC := src tests migrations scripts

.PHONY: sync-configs backup-now telegram-chat-id telegram-test up-monitoring help install lock lint format typecheck test cov check clean up down ps logs migrate schema test-integration

help:
	@echo "install    Create .venv from uv.lock"
	@echo "lock       Re-resolve uv.lock and export requirements.lock (Docker)"
	@echo "lint       ruff check + ruff format --check"
	@echo "format     Apply ruff fixes and formatting"
	@echo "sync-configs     Upsert configs/sites/*.yaml into crawler_configs (host, needs the stack up)"
	@echo "backup-now       Dump Postgres and Mongo to ./backups right now"
	@echo "schema     Regenerate sql/init.sql from migrations/ (after adding a migration)"
	@echo "test-integration  PostGIS + MongoDB in throwaway containers (needs Docker)"
	@echo "typecheck  mypy (strict)"
	@echo "test       Unit and contract tests"
	@echo "cov        Tests with coverage report"
	@echo "check      lint + typecheck + test (what CI runs)"
	@echo "up         Start the local stack (needs .env, see .env.example)"
	@echo "down       Stop the stack (data volumes are kept)"
	@echo "ps         Show service status and health"
	@echo "logs       Follow logs (make logs S=kafka for one service)"
	@echo "migrate    Apply pending Alembic migrations to the database in .env"

install:
	uv sync --frozen

lock:
	uv lock
	uv export --frozen --no-dev --no-emit-project --no-header -o requirements.lock

lint:
	$(RUN) ruff check $(SRC)
	$(RUN) ruff format --check $(SRC)

format:
	$(RUN) ruff check --fix $(SRC)
	$(RUN) ruff format $(SRC)

typecheck:
	$(RUN) mypy

test:
	$(RUN) pytest

test-integration:
	$(RUN) pytest -m integration --no-cov

cov:
	$(RUN) pytest --cov --cov-report=term-missing

check: lint typecheck test

clean:
	find . -type d \( -name __pycache__ -o -name .pytest_cache -o -name .mypy_cache -o -name .ruff_cache \) -prune -exec rm -rf {} +

up:
	@test -f .env || { echo "Missing .env: copy .env.example to .env and set the passwords."; exit 1; }
	$(COMPOSE) up -d

down:
	$(COMPOSE) down

ps:
	$(COMPOSE) ps

logs:
	$(COMPOSE) logs -f --tail=100 $(S)

migrate:
	$(RUN) alembic upgrade head

schema:
	$(RUN) python scripts/generate_init_sql.py

telegram-chat-id:
	$(RUN) realestate telegram-chat-id

telegram-test:
	$(RUN) realestate telegram-test

up-monitoring: .env
	$(COMPOSE) --profile monitoring up -d --build --remove-orphans

sync-configs:
	$(RUN) realestate sync-configs

backup-now:
	$(COMPOSE) run --rm pg-backup once
	$(COMPOSE) run --rm mongo-backup once

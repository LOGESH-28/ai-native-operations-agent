.PHONY: up seed test down logs
up:
	docker compose up -d --build

# Idempotent: applies migrations (advisory-locked) then imports $(ASSESSMENT_DATA_DIR) documents.
seed:
	docker compose run --rm api sh -c "alembic upgrade head && python -m app.seed"

# Real application tests, inside containers (needs only docker + make). Uses a throwaway DB
# `assessment_test` on the same Postgres, and the kit fixture gateway for fault injection.
test:
	docker compose build api
	docker compose up -d --build db kit
	docker compose run --rm --no-deps -e DB_POOL=null api python -m pytest

down:
	docker compose down

logs:
	docker compose logs -f api worker

.PHONY: install up down ps logs run worker beat health migrate migrate-new admin openapi lint format test

# Windows venv layout differs from POSIX: pick Scripts/ on Windows_NT.
ifeq ($(OS),Windows_NT)
VENV_BIN := .venv/Scripts
PYTHON := python
else
VENV_BIN := .venv/bin
PYTHON := python3
endif

install:
	cd backend && $(VENV_BIN)/pip install -r requirements-dev.txt

up:
	cd deploy && docker compose up -d

down:
	cd deploy && docker compose down

ps:
	cd deploy && docker compose ps

logs:
	cd deploy && docker compose logs -f

run:
	cd backend && $(VENV_BIN)/uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

worker:
	cd backend && $(VENV_BIN)/celery -A app.workers.celery_app worker --loglevel=info --pool=solo

beat:
	cd backend && $(VENV_BIN)/celery -A app.workers.celery_app beat --loglevel=info

health:
	curl -s http://localhost:8000/api/v1/health | $(PYTHON) -m json.tool

migrate:
	cd backend && $(VENV_BIN)/alembic upgrade head

migrate-new:
	cd backend && $(VENV_BIN)/alembic revision --autogenerate -m "$(m)"

admin:
	cd backend && $(VENV_BIN)/python scripts/create_admin.py --email "$(email)" --password "$(password)"

openapi:
	cd backend && APP_ENV=dev $(VENV_BIN)/python scripts/export_openapi.py

lint:
	cd backend && $(VENV_BIN)/ruff check .

format:
	cd backend && $(VENV_BIN)/ruff format . && $(VENV_BIN)/ruff check --fix .

test:
	cd backend && $(VENV_BIN)/pytest -q


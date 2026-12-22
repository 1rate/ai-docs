# Подготовка среды разработки

Чеклист локальной среды для backend.

## 1. Python

1. Установи Python **3.11+** (Docker-образ и CI используют 3.12; для macOS удобно `brew install python@3.12` или pyenv).
2. Проверь: `python3 --version`.
3. В каталоге `backend/` создай виртуальное окружение:
   ```bash
   cd backend
   python3 -m venv .venv
   source .venv/bin/activate
   ```
   На Windows: `.venv\Scripts\activate`.
4. Обнови pip: `pip install -U pip`.
5. Установи зависимости разработки:
   ```bash
   pip install -r requirements-dev.txt
   ```
   `requirements-dev.txt` подключает runtime `requirements.txt` (FastAPI, SQLAlchemy, Qdrant, MinIO, Redis, Celery, LiteLLM-клиент через HTTP, Langfuse, fastembed) и dev-пакеты (`pytest`, `pytest-asyncio`, `ruff`). Пакеты ставятся только в `.venv`.

## 2. IDE / Cursor

- Открой репозиторий целиком (`ai-docs`).
- Выбери интерпретатор: `backend/.venv/bin/python` (Windows: `backend\.venv\Scripts\python.exe`).
- Полезно расширение / поддержка Python + Pylance.

## 3. Docker (инфра)

Для Postgres, Redis, MinIO, Qdrant, LiteLLM, Langfuse и Celery-воркера используется Docker Compose из `deploy/`.

1. Установи Docker Desktop.
2. Проверь: `docker version` и `docker compose version`.
3. Поднять стек:
   ```bash
   cd deploy
   docker compose up -d
   docker compose ps
   ```
   Подробности сервисов, портов и переменных — [deploy/README.md](../deploy/README.md).

4. Проверить API и воркер:
   ```bash
   curl -s http://localhost:8000/api/v1/health
   cd deploy && docker compose exec worker celery -A app.workers.celery_app inspect registered
   ```

## 4. Переменные окружения

- Для локального запуска скопируй `backend/.env.example` → `backend/.env`.
- Для compose-стека — `deploy/.env.example` → `deploy/.env` (секреты и upstream-ключи).
- В `.env` — секреты и URL (БД, Redis, Qdrant, MinIO, LiteLLM/LLM, Langfuse). **Не коммить `.env`.**

## 5. Полезные команды

- `make lint` — `ruff check .`
- `make format` — `ruff format . && ruff check --fix .`
- `make test` — `pytest -q` в `backend/`
- `make migrate` — `alembic upgrade head`
- `make admin email=... password=...` — создать/обновить администратора
- `make openapi` — обновить `docs/api/openapi.json`

## Порядок освоения

1. FastAPI и health-эндпоинт (`GET /api/v1/health`).
2. PostgreSQL и модель документов.
3. Загрузка файла в MinIO + метаданные в Postgres.
4. Чанкинг, эмбеддинги и гибридный поиск в Qdrant (dense + BM25).
5. Чат: история, RAG, потоковые SSE-ответы и цитаты.
6. Redis-кеш эмбеддингов и результатов поиска с версией индекса.

# Backend

Python + FastAPI. Учебный RAG-чатбот по правовым документам.

## Структура `app/`

| Папка | Назначение |
|-------|------------|
| `api/v1/` | HTTP-эндпоинты (роутеры): документы, чат, health |
| `core/` | Настройки (`settings`), общие константы, зависимости |
| `db/` | Подключение к PostgreSQL, сессии, миграции-хелперы |
| `models/` | SQLAlchemy-модели (таблицы БД) |
| `schemas/` | Pydantic-схемы запросов/ответов API |
| `services/` | Бизнес-логика: загрузка документов, RAG, LLM, кеш |
| `workers/` | Фоновые задачи (индексация документа → чанки → вектора) |

## Основные эндпоинты

- `POST /api/v1/auth/register|login|refresh|logout`, `GET /api/v1/auth/me`
- `POST/GET/PATCH/DELETE /api/v1/documents`, `GET /api/v1/documents/{id}/download` (admin)
- `POST/GET/PATCH/DELETE /api/v1/chats`, `GET /api/v1/chats/{id}/messages`,
  `POST /api/v1/chats/{id}/messages` (SSE), `POST /api/v1/chats/{id}/messages/{message_id}/regenerate`
- `GET/PATCH /api/v1/admin/users`, `GET /api/v1/admin/stats`, `GET /api/v1/admin/stats/costs`,
  `GET /api/v1/admin/index/status`, `POST /api/v1/admin/reindex`
- `GET /api/v1/health`

## Локальный запуск

Из папки `backend/`:

```bash
cd backend
source .venv/bin/activate   # Windows: .venv\Scripts\activate
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

Проверка:

- Health: http://localhost:8000/api/v1/health  
  (возвращает `status`, `app`, `version`, `uptime_seconds`, `env` и `checks` по `postgres`, `redis`, `qdrant`, `minio`, если `docker compose up -d` в `deploy/`)
- Swagger: http://localhost:8000/docs

Остановка: `Ctrl+C` в терминале. Выход из venv: `deactivate`.

В Cursor выбери интерпретатор `backend/.venv/bin/python` (Windows: `backend\.venv\Scripts\python.exe`).

Окружение подробнее — `docs/dev-setup.md`.

## Инфра (Docker)

```bash
cd deploy
docker compose up -d
```

Подробности: `deploy/README.md`. Для локального API скопируй `.env.example` → `.env` в `backend/`, если ещё нет.

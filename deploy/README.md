# Deploy / локальная инфраструктура

Полный стек в Docker Compose: Postgres, Redis, MinIO, Qdrant, LiteLLM,
backend API, Celery worker, Celery beat, Langfuse 4 (web, worker,
postgres, ClickHouse) и служебные one-shot-job'ы.

## Сервисы и порты

| Сервис | Порт | Назначение |
|--------|------|------------|
| `postgres` | `5432` | Метаданные, чаты, сообщения, текст чанков |
| `redis` | `6379` | Брокер Celery, blacklist, rate limit, кеш эмбеддингов/поиска (DB 0) |
| `minio` | `9000` / `9001` | Файлы документов, события Langfuse (`langfuse` bucket) |
| `qdrant` | `6333` / `6334` | Вектора чанков (dense + sparse bm25) |
| `litellm` | `4000` | Единый LLM/Embedding gateway |
| `api` | `8000` | FastAPI, при старте выполняет `alembic upgrade head` |
| `worker` | - | Celery worker (`app.workers.celery_app`) |
| `beat` | - | Celery beat, requeue зависших документов раз в 60 с |
| `langfuse-web` | `3001` -> `3000` | UI и API Langfuse |
| `langfuse-worker` | - | Обработка событий Langfuse |
| `langfuse-postgres` | - | БД Langfuse |
| `clickhouse` | внутри сети `8123` | Хранилище трейсов Langfuse (TTL 30 дней) |
| `minio-init` | - | Создаёт bucket `langfuse` и lifecycle 30 дней |
| `langfuse-clickhouse-ttl` | - | Применяет TTL-миграцию ClickHouse после старта Langfuse |

## Секреты и .env

`deploy/.env` (не коммитится; шаблон в `deploy/.env.example`):

- `UPSTREAM_API_KEY`: ключ провайдера LLM (задаёт владелец). Уходит только в
  LiteLLM как upstream-ключ. В backend не передаётся.
- `LITELLM_MASTER_KEY`: мастер-ключ LiteLLM, его же используют backend как
  `LLM_API_KEY` и `EMBEDDING_API_KEY`.
- `UPSTREAM_API_BASE`: по умолчанию `https://api.tokenrouter.com/v1`.
- `EMBEDDING_UPSTREAM_API_BASE` / `EMBEDDING_UPSTREAM_API_KEY`: отдельный
  upstream для эмбеддингов, если он не совпадает с chat-upstream.
- `LLM_MODEL` / `EMBEDDING_MODEL`: имена моделей, должны совпадать с `model_name`
  в `deploy/litellm/config.yaml`.
- `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY`: ключи проекта Langfuse.
  Если оставить пустыми при первом старте, Langfuse создаст проект, но ключи
  нужно затем прописать в `deploy/.env` и перезапустить `api`/`worker`.
- `NEXTAUTH_SECRET`, `SALT`, `ENCRYPTION_KEY` (64 hex): секреты Langfuse.

Список ключей не хранится в репозитории и не попадает в git, OpenAPI, логи и тесты.
Backend-сервисы (`api`, `worker`, `beat`) не получают `deploy/.env` целиком: compose
передаёт только переменные из `x-backend-env`, поэтому upstream-ключ и секреты
Langfuse в них не попадают. `backend/.dockerignore` исключает `.env` и `.venv` из образа.

## Запуск

```bash
cp deploy/.env.example deploy/.env   # заполнить секреты
cd deploy
docker compose up -d
docker compose ps
```

Если не хватает RAM, Langfuse можно поднять отдельно позже:

```bash
cd deploy
docker compose up -d postgres redis minio qdrant litellm api worker beat
docker compose up -d langfuse-postgres clickhouse langfuse-web langfuse-worker minio-init
```

Остановить только Langfuse:

```bash
cd deploy && docker compose stop langfuse-web langfuse-worker
```

Остановка всего стека: `docker compose down`. Сброс данных: `docker compose down -v`.

Миграции запускает сам сервис `api` при старте (`alembic upgrade head` перед
`uvicorn`). Вручную:

```bash
cd deploy && docker compose run --rm api alembic upgrade head
```

Админ создаётся скриптом:

```bash
cd deploy && docker compose run --rm api python scripts/create_admin.py \
  --email admin@example.com --password admin12345
```

## Проверка

```bash
curl -s http://localhost:8000/api/v1/health
# status ok|degraded, version "0.1.0", uptime_seconds >= 0, checks с postgres/redis/qdrant/minio
curl -s -H "Authorization: Bearer $LITELLM_MASTER_KEY" http://localhost:4000/v1/models
curl -s http://localhost:3001/api/public/health
docker compose exec worker celery -A app.workers.celery_app inspect ping
# pong
docker compose exec worker celery -A app.workers.celery_app inspect registered
# в списке documents.process и documents.requeue_stale
```

## LiteLLM

`deploy/litellm/config.yaml` задаёт два `model_name`, совпадающие с
`LLM_MODEL` и `EMBEDDING_MODEL` backend:

- `deepseek/deepseek-v4.1-flash-1214-free`: chat;
- `text-embedding-3-small`: embeddings.

Имена должны совпадать в обоих местах: при смене модели менять
`deploy/litellm/config.yaml` и `deploy/.env` (`LLM_MODEL`/`EMBEDDING_MODEL`).

Embeddings: если upstream не поддерживает `/v1/embeddings` (404/400),
задать `EMBEDDING_UPSTREAM_API_BASE`/`EMBEDDING_UPSTREAM_API_KEY` для LiteLLM
и соответствующие `EMBEDDING_API_BASE`/`EMBEDDING_API_KEY` в backend (в compose
backend уже направлен на LiteLLM `http://litellm:4000/v1`, поэтому менять нужно
только deployment в `config.yaml`). Chat-путь от этого не зависит.

## Векторный поиск и переиндексация

Коллекция Qdrant `document_chunks` (настройка `QDRANT_COLLECTION`) должна иметь
гибридную схему: именованный вектор `dense` и разреженный `bm25`. Старая
dense-only коллекция (или несовпадение `EMBEDDING_DIMENSIONS`) отклоняется с
ошибкой `Legacy Qdrant collection schema; drop or rename the collection and reindex`
(или сообщением о размере вектора). API при старте логирует предупреждение, а
`GET /admin/index/status` возвращает `collection_problem` с описанием проблемы.
Перед первым запуском на чистом Qdrant коллекция создаётся автоматически.
Для существующего деплоя с dense-only коллекцией:

```bash
# 1. Остановить api/worker/beat, удалить старую коллекцию (или сменить QDRANT_COLLECTION)
curl -X DELETE http://localhost:6333/collections/document_chunks
cd deploy && docker compose up -d api worker beat
# 2. Переиндексировать все документы и дождаться пустого items в /admin/index/status
cd deploy && docker compose exec api python scripts/reindex_all.py
curl -s -b /tmp/cookies http://localhost:8000/api/v1/admin/index/status
```

FastEmbed-модель BM25 (`Qdrant/bm25`) прогревается при старте API и worker; кеш
хранится в volume `fastembed_cache` (`/tmp/fastembed_cache`). Для офлайн-старта
без сети положить модель в этот volume заранее или задать
`FASTEMBED_CACHE_PATH`/`HF_HUB_OFFLINE=1`; при отсутствии модели и сети
прогрев пишет предупреждение, а первая загрузка/поиск завершится ошибкой.

## Langfuse: хранение 30 дней

- Трейсы: TTL 30 дней в ClickHouse (`deploy/langfuse/clickhouse-ttl.sql`),
  применяется сервисом `langfuse-clickhouse-ttl` (`clickhouse-ttl.sh`) после того,
  как Langfuse создаст таблицы `traces`, `observations`, `scores`, `events_full`,
  `events_core`.
- События и медиа: lifecycle 30 дней на bucket `langfuse` в MinIO через
  `minio-init` (`mc ilm rule add --expire-days 30 local/langfuse`). Для S3-загрузок
  Langfuse задаётся регион (`LANGFUSE_S3_*_UPLOAD_REGION`, по умолчанию `us-east-1`).
- Встроенный Data Retention Langfuse в self-hosted доступен только в
  Enterprise Edition, поэтому не используется.
- Langfuse подключается к Redis DB 1 через `REDIS_CONNECTION_STRING`
  (`REDIS_DB` у Langfuse нет); backend и Celery используют DB 0.
- Перед применением TTL сверяйте колонки: `SHOW TABLES` и `DESCRIBE <table>`
  в ClickHouse; если имя колонки отличается, поправить SQL.

## Worker и beat

- `worker`: `celery -A app.workers.celery_app worker -l info`;
- `beat`: `celery -A app.workers.celery_app beat -l info --schedule=/tmp/celerybeat-schedule`.
  Без beat зависшие `pending`/`processing` документы не возвращаются в очередь.
  Schedule в `/tmp` живёт в пределах контейнера; для постоянного расписания
  смонтировать volume.

Локально на Windows (вне Docker) команды те же через `.venv/Scripts/celery.exe`.

## MinIO Console

Логин/пароль: `minioadmin` / `minioadmin` (если не переопределены в `.env`).
Postgres: `ai_docs` / `ai_docs` / `ai_docs`. Qdrant UI: http://localhost:6333/dashboard.

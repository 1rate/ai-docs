# Архитектура

Схема «клиент ↔ система»: [system-interaction.md](./system-interaction.md).  
Общий пайплайн: ниже и в том же файле (sequence-диаграммы).

## Цель продукта

Чат-бот по правовым документам: ответы опираются на загруженную базу знаний (RAG), а не на «общие знания» модели.

## Роли

| Роль | Возможности |
|------|----------------|
| `user` | чат (свои диалоги), скачивание процитированных документов |
| `admin` | чат + управление документами, admin API (пользователи, статистика, расходы, статус индексации, переиндексация) |

Auth: access JWT (15 минут, JSON + httpOnly cookie) + refresh (7 дней, БД, только httpOnly cookie) с ротацией; logout с blacklist access в Redis.

## Стек

| Компонент | Роль |
|-----------|------|
| FastAPI | HTTP API |
| PostgreSQL | users, chats, messages, documents, текст чанков, refresh_tokens, document_index_status |
| Qdrant | вектора чанков (dense + sparse BM25), гибридный поиск RRF |
| MinIO | исходные файлы (PDF/DOCX/TXT), presigned-ссылки на скачивание |
| Redis | брокер Celery, blacklist access, rate limit, кеш эмбеддингов и поиска |
| Celery worker / beat | `make worker` индексация документов; `make beat` requeue зависших |
| LiteLLM | шлюз к LLM/embedding-провайдерам (OpenAI-совместимый API) |
| Langfuse | трассировка RAG/LLM (опционально, при заданных ключах) |
| FastEmbed | sparse BM25-эмбеддинги (`Qdrant/bm25`) |

## Общий пайплайн

```mermaid
flowchart TB
  subgraph Client
    FE[Frontend / Swagger]
  end

  subgraph API["Backend FastAPI"]
    AUTH[Auth]
    DOCS[Documents API]
    CHAT[Chats API]
    ADMIN[Admin API]
  end

  subgraph Async["Фон"]
    Q[(Redis / Celery)]
    W[Indexer worker + beat]
  end

  subgraph Data
    PG[(PostgreSQL)]
    S3[(MinIO)]
    QD[(Qdrant)]
    RD[(Redis cache)]
  end

  subgraph AI["Модели через LiteLLM"]
    LIT[LiteLLM gateway]
    EMB[Embeddings]
    LLM[Chat LLM]
  end

  subgraph Observability["Наблюдаемость"]
    LF[Langfuse]
  end

  subgraph Planned["Запланированные слои"]
    PR[Presidio — PII]
    LG[LangGraph — ветвления]
    LC[LangChain — опциональный glue]
  end

  FE --> AUTH
  FE --> DOCS
  FE --> CHAT
  FE --> ADMIN

  AUTH --> PG
  AUTH --> RD
  DOCS --> S3
  DOCS --> PG
  DOCS --> Q
  DOCS --> QD
  ADMIN --> PG
  ADMIN --> Q

  Q --> W
  W --> S3
  W --> PG
  W --> LIT
  W --> QD
  W -.-> PR

  CHAT --> PG
  CHAT --> QD
  CHAT --> RD
  CHAT --> LIT
  LIT --> EMB
  LIT --> LLM
  CHAT -.-> PR
  CHAT -.-> LG
  CHAT -.-> LC

  EMB -.-> LF
  LLM -.-> LF
```

### A. Индексация документа

1. Admin: `POST /documents` (файл).
2. API: файл → MinIO; метаданные → Postgres (`pending`); Celery-задача `documents.process` → Redis.
3. Worker (под per-document advisory lock):
   - скачать из MinIO;
   - извлечь текст (PDF/DOCX/TXT, DOCX-таблицы сохраняются);
   - *(запланировано: Presidio)*;
   - нарезать чанки с привязкой к странице/разделу;
   - эмбеддинги dense через LiteLLM + sparse BM25 через FastEmbed;
   - текст чанков → Postgres;
   - вектора + payload → Qdrant;
   - `DocumentIndexStatus` + статус `ready` / `failed`.
4. Удаление: advisory lock → удаление из Postgres (+ cascade чанков, citations `SET NULL`) и commit → удаление векторов в Qdrant и файла в MinIO best-effort.
5. Beat-задача `documents.requeue_stale` раз в 60 секунд возвращает в очередь зависшие `pending`/`processing`.

### B. Чат с RAG

1. User/Admin: `POST /chats/{id}/messages`.
2. Сохранить user-message в Postgres.
3. Embedding вопроса (кеш в Redis) → гибридный поиск top-k в Qdrant (dense + BM25, RRF; кеш поиска в Redis).
4. Prompt: system («только по контексту») + чанки + последние N сообщений.
5. LLM через LiteLLM → потоковые токены SSE `token` по мере генерации.
6. По завершении: structured `LegalAnswer` (answer + citations) → Postgres, SSE `citation` → `done` / `error`.
7. `GET /chats/{id}/messages` — история с вложенными citations и пагинацией.

## Хранилища: зачем разделены

- **MinIO**: бинарники.
- **PostgreSQL**: транзакционные данные и текст чанков (удобно JOIN / аудит).
- **Qdrant**: быстрый гибридный векторный поиск; не смешиваем с OLTP.
- **Redis**: эфемерное состояние: брокер Celery, blacklist токенов, rate limit, кеш эмбеддингов и результатов поиска с версией индекса.

## Инструменты

| Инструмент | Назначение | Статус |
|------------|-------------|--------|
| **LiteLLM** | единый слой OpenAI / Ollama / другие для embed + chat | реализовано (`deploy/litellm/config.yaml`) |
| **Langfuse** | трейсы промптов, latency, стоимость, отладка ответов | реализовано (self-hosted в compose) |
| **Presidio** | PII в логах / промптах / (опционально) индексе | план |
| **LangGraph** | ветвления: уточнение, отказ без контекста, проверка цитат | план |
| **LangChain** | опциональный glue retriever/prompt; не фундамент | план (по желанию) |

Redis-кеш реализован для эмбеддингов и результатов поиска (версионные ключи, инвалидация по версии индекса); кеш ответов LLM не используется.

## Статус модулей

| Модуль | Статус |
|--------|--------|
| Health, config, Docker (PG/Redis/MinIO/Qdrant/LiteLLM/Langfuse) | есть |
| Auth (register/login/refresh/logout, cookies, rotation, reuse detection) | есть |
| Rate limit (login/register/refresh по IP; upload/chat по user) | есть |
| Documents CRUD + presigned download + Celery + worker индексации | есть |
| Chats CRUD + regeneration/variants | есть |
| Messages + RAG answer (SSE + citations + page/section) | есть |
| Гибридный поиск Qdrant (dense + BM25, RRF) | есть |
| Redis-кеш эмбеддингов и поиска | есть |
| Admin API (users, stats, costs, index/status, reindex) | есть |
| LiteLLM / Langfuse | есть |
| Presidio / LangGraph / LangChain | план |
| Password reset (P3) | отложен (нет SMTP) |
| Frontend UI | заглушка |

## Контракт для фронта

- Живой API: `/docs`, `/openapi.json` на запущенном бекенде.
- Офлайн-снимок: [api/](./api/) (GitHub Pages) — обновляется `make openapi` / CI.

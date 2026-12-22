# ai-docs

Учебный проект: чат-бот по правовым документам с RAG-надстройкой.

## Структура репозитория

```
ai-docs/
├── backend/     # FastAPI: API, RAG, чат, интеграции
├── frontend/    # UI (позже)
├── deploy/      # docker-compose, nginx, init SQL и т.п.
└── docs/        # Архитектура, решения, заметки по обучению
```

## Стек (бекенд)

| Компонент | Роль |
|-----------|------|
| FastAPI | HTTP API |
| PostgreSQL | Метаданные, чаты, текст чанков |
| Qdrant | Векторный поиск (эмбеддинги) |
| MinIO | Файлы исходных документов (PDF/DOCX/…) |
| Redis | Брокер Celery, blacklist, rate limit, кеш эмбеддингов и поиска |
| LiteLLM | Единый шлюз к LLM/embedding-провайдерам |

Архитектура и пайплайн (as-is / to-be, LiteLLM/Langfuse/…): [docs/architecture.md](docs/architecture.md).  
Взаимодействие с клиентом (sequence): [docs/system-interaction.md](docs/system-interaction.md).

## Быстрый старт

```bash
make up                          # весь compose-стек, включая API на :8000
make migrate                     # применить миграции БД
make admin email=admin@example.com password=admin12345
make worker                      # индексация документов (и make beat в другом терминале)
make health
make down
```

Если API запускать локально вместо контейнера `api` (оба слушают `:8000`):
`cd deploy && docker compose up -d postgres redis minio qdrant litellm langfuse-web`,
затем `make run`.

Auth:
- `POST /api/v1/auth/register`
- `POST /api/v1/auth/login` — access (15м) в JSON и httpOnly cookie, refresh (7д) только в httpOnly cookie
- `POST /api/v1/auth/refresh` — ротация refresh (cookie)
- `POST /api/v1/auth/logout` — revoke refresh + blacklist access в Redis + clear cookies
- `GET /api/v1/auth/me` — cookie или `Authorization: Bearer`

Documents (admin): `POST/GET/DELETE /api/v1/documents`. После upload: `make worker` (индексация) и `make beat` (повторная постановка зависших документов).

Для индексации в `backend/.env` нужен `LLM_API_KEY`.  
Живой Swagger: http://localhost:8000/docs  

Офлайн-схема для фронта: `make openapi` → `docs/api/` (+ автообновление в CI).  
Настройка Pages/Actions: [docs/api/README.md](docs/api/README.md).

Локально / CI: `make lint`, `make format`, `make test` (workflow `.github/workflows/ci.yml`).


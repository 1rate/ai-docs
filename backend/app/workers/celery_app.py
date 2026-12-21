import asyncio
from collections.abc import Coroutine
from typing import Any

from celery import Celery

from app.core.config import settings

celery_app = Celery("ai_docs", broker=settings.redis_url, backend=settings.redis_url)
celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_reject_on_worker_lost=True,
    task_ignore_result=True,
    broker_connection_retry_on_startup=True,
    beat_schedule={
        "requeue-stale-documents": {
            "task": "documents.requeue_stale",
            "schedule": 60.0,
        },
    },
)

# One loop per worker process: asyncpg connections are bound to the loop they
# were created on, so asyncio.run() per task would poison the SQLAlchemy pool.
_loop: asyncio.AbstractEventLoop | None = None


def run_async(coro: Coroutine[Any, Any, Any]) -> Any:
    global _loop
    if _loop is None or _loop.is_closed():
        _loop = asyncio.new_event_loop()
    return _loop.run_until_complete(coro)


@celery_app.task(name="documents.process", bind=True, max_retries=3, default_retry_delay=10)
def process_document_task(self, document_id: str, force: bool = False) -> None:
    from app.workers.indexer import process_document_async

    try:
        run_async(process_document_async(document_id, force=force))
    except Exception as exc:
        raise self.retry(exc=exc) from exc


@celery_app.task(name="documents.requeue_stale")
def requeue_stale_task() -> int:
    from app.workers.indexer import requeue_stale_async

    return run_async(requeue_stale_async())

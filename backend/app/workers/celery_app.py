import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

from celery import Celery
from celery.signals import worker_ready

from app.core.config import settings

logger = logging.getLogger(__name__)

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


@celery_app.task(name="documents.reindex")
def reindex_documents_task(document_ids: list[str]) -> None:
    # One broker publish from the API: either the whole batch is accepted or the
    # API gets a 503 and nothing is scheduled.
    for document_id in document_ids:
        process_document_task.delay(document_id, force=True)


@worker_ready.connect
def _warmup_sparse_model(**_kwargs: Any) -> None:
    from app.services import sparse_embeddings

    try:
        sparse_embeddings.warmup()
    except Exception:
        logger.warning(
            "FastEmbed warmup failed; the sparse model will be loaded on first use",
            exc_info=True,
        )

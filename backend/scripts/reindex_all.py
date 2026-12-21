import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db.session import AsyncSessionLocal
from app.models.document import Document
from app.workers.celery_app import process_document_task
from sqlalchemy import select


async def _document_ids() -> list[str]:
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(Document.id))
        return [str(document_id) for document_id in result.scalars().all()]


def main() -> None:
    document_ids = asyncio.run(_document_ids())
    for document_id in document_ids:
        # force: ready documents are skipped by the worker unless asked explicitly.
        process_document_task.delay(document_id, force=True)
    print(f"Scheduled reindex for {len(document_ids)} documents")


if __name__ == "__main__":
    main()

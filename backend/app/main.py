import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.router import api_router
from app.core.config import settings, validate_production_settings
from app.core.tracing import flush_langfuse
from app.services import qdrant_store, sparse_embeddings

logger = logging.getLogger(__name__)

validate_production_settings(settings)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await qdrant_store.warn_if_collection_schema_is_legacy()
    try:
        await asyncio.to_thread(sparse_embeddings.warmup)
    except Exception:
        logger.warning(
            "FastEmbed warmup failed; the sparse model will be loaded on first use",
            exc_info=True,
        )
    yield
    flush_langfuse()


app = FastAPI(
    title=settings.app_name,
    debug=settings.debug,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(api_router)

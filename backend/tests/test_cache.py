import uuid
from types import SimpleNamespace

import pytest
from app.core.config import settings
from app.services import cache, embeddings, qdrant_store
from qdrant_client import models


class FakeRedis:
    def __init__(self, *, broken: bool = False) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.broken = broken

    def _check(self) -> None:
        if self.broken:
            raise ConnectionError("redis down")

    async def get(self, key: str):
        self._check()
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self._check()
        self.store[key] = value
        if ex is not None:
            self.ttls[key] = ex

    async def incr(self, key: str) -> int:
        self._check()
        self.store[key] = str(int(self.store.get(key, "0")) + 1)
        return int(self.store[key])


@pytest.fixture
def fake_redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(cache, "get_redis", lambda: fake)
    monkeypatch.setattr(embeddings.cache, "get_redis", lambda: fake)
    monkeypatch.setattr(qdrant_store.cache, "get_redis", lambda: fake)
    return fake


def _vector_for(text: str) -> list[float]:
    return [float(len(text)), float(ord(text[0]))]


def _patch_embed_http(monkeypatch, calls: list):
    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            # Vector depends on the text, so mixed cache hit/miss order is asserted.
            return {
                "data": [
                    {"index": index, "embedding": _vector_for(text)}
                    for index, text in enumerate(calls[-1])
                ]
            }

    class FakeClient:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc) -> bool:
            return False

        async def post(self, _url, *, headers=None, json=None):
            calls.append(list(json["input"]))
            return FakeResponse()

    monkeypatch.setattr(embeddings.settings, "llm_api_key", "test-key")
    monkeypatch.setattr(embeddings, "httpx", SimpleNamespace(AsyncClient=FakeClient))


@pytest.mark.asyncio
async def test_embed_texts_cached_second_call_does_not_hit_http(fake_redis, monkeypatch) -> None:
    calls: list = []
    _patch_embed_http(monkeypatch, calls)

    first = await embeddings.embed_texts(["договор аренды"])
    second = await embeddings.embed_texts(["договор аренды"])

    assert first == second
    assert len(calls) == 1
    assert any(key.startswith("cache:emb:") for key in fake_redis.store)
    assert all(not key.startswith("cache:answer:") for key in fake_redis.store)


@pytest.mark.asyncio
async def test_embed_texts_multi_text_skips_cache_and_keeps_input_order(
    fake_redis, monkeypatch
) -> None:
    calls: list = []
    _patch_embed_http(monkeypatch, calls)
    await embeddings.embed_texts(["two"])

    result = await embeddings.embed_texts(["one", "two"])

    assert len(calls) == 2
    assert calls[1] == ["one", "two"]  # multi-text batches are not cached
    assert result == [_vector_for("one"), _vector_for("two")]
    assert fake_redis.store.get(embeddings._cache_key("one")) is None

    result = await embeddings.embed_texts(["three", "two", "one"])
    assert calls[2] == ["three", "two", "one"]
    assert fake_redis.store.get(embeddings._cache_key("three")) is None
    # "two" was cached by the earlier single-text call and stays cached.
    assert fake_redis.store.get(embeddings._cache_key("two")) is not None
    assert result == [_vector_for("three"), _vector_for("two"), _vector_for("one")]


@pytest.mark.asyncio
async def test_cache_entries_get_configured_ttl(fake_redis, monkeypatch) -> None:
    calls: list = []
    _patch_embed_http(monkeypatch, calls)
    client = _patch_qdrant(monkeypatch)

    await embeddings.embed_texts(["one"])
    await qdrant_store.search_similar("статья 12", [0.1], limit=3)

    emb_key = next(key for key in fake_redis.store if key.startswith("cache:emb:"))
    search_key = next(key for key in fake_redis.store if key.startswith("cache:search:"))
    assert fake_redis.ttls[emb_key] == settings.cache_embedding_ttl_seconds
    assert fake_redis.ttls[search_key] == settings.cache_search_ttl_seconds
    assert client.query_calls == 1


@pytest.mark.asyncio
async def test_cache_set_with_non_positive_ttl_stores_nothing(fake_redis) -> None:
    await cache.cache_set_json("cache:test:zero", {"a": 1}, 0)
    await cache.cache_set_json("cache:test:negative", {"a": 1}, -5)

    assert fake_redis.store == {}


class FakeQdrantClient:
    def __init__(self) -> None:
        self.query_calls = 0

    async def query_points(self, **kwargs):
        self.query_calls += 1
        point = models.ScoredPoint(
            id=str(uuid.uuid4()),
            version=0,
            score=0.9,
            payload={"chunk_id": "c", "document_id": "d", "content": "текст"},
            vector=None,
        )
        return SimpleNamespace(points=[point])


def _patch_qdrant(monkeypatch):
    client = FakeQdrantClient()
    monkeypatch.setattr(qdrant_store, "get_qdrant_client", lambda: client)
    monkeypatch.setattr(qdrant_store, "_ensure_done", True)

    async def embed_query(_text: str):
        return models.SparseVector(indices=[1], values=[1.0])

    monkeypatch.setattr(qdrant_store, "embed_sparse_query", embed_query)
    return client


@pytest.mark.asyncio
async def test_search_similar_cached_second_call_does_not_hit_qdrant(
    fake_redis, monkeypatch
) -> None:
    client = _patch_qdrant(monkeypatch)

    first = await qdrant_store.search_similar("статья 12", [0.1, 0.2], limit=3)
    second = await qdrant_store.search_similar("статья 12", [0.1, 0.2], limit=3)

    assert client.query_calls == 1
    assert [str(p.id) for p in first] == [str(p.id) for p in second]
    assert second[0].score == first[0].score
    assert second[0].payload == first[0].payload
    assert any(key.startswith("cache:search:") for key in fake_redis.store)
    assert all(not key.startswith("cache:answer:") for key in fake_redis.store)


@pytest.mark.asyncio
async def test_search_cache_key_includes_limit_and_document(fake_redis, monkeypatch) -> None:
    client = _patch_qdrant(monkeypatch)

    await qdrant_store.search_similar("статья 12", [0.1], limit=3)
    await qdrant_store.search_similar("статья 12", [0.1], limit=5)
    await qdrant_store.search_similar("статья 12", [0.1], limit=3, document_id=uuid.uuid4())

    assert client.query_calls == 3


@pytest.mark.asyncio
async def test_bump_index_version_invalidates_search_cache(fake_redis, monkeypatch) -> None:
    client = _patch_qdrant(monkeypatch)

    await qdrant_store.search_similar("статья 12", [0.1], limit=3)
    await cache.bump_index_version()
    await qdrant_store.search_similar("статья 12", [0.1], limit=3)

    assert client.query_calls == 2
    assert fake_redis.store[cache.INDEX_VERSION_KEY] == "1"


@pytest.mark.asyncio
async def test_redis_failure_falls_back_to_live_calls(monkeypatch) -> None:
    broken = FakeRedis(broken=True)
    monkeypatch.setattr(cache, "get_redis", lambda: broken)
    monkeypatch.setattr(embeddings.cache, "get_redis", lambda: broken)
    monkeypatch.setattr(qdrant_store.cache, "get_redis", lambda: broken)
    embed_calls: list = []
    _patch_embed_http(monkeypatch, embed_calls)
    client = _patch_qdrant(monkeypatch)

    assert await embeddings.embed_texts(["one"]) == [_vector_for("one")]
    assert await embeddings.embed_texts(["one"]) == [_vector_for("one")]
    assert len(embed_calls) == 2
    await qdrant_store.search_similar("статья 12", [0.1], limit=3)
    await qdrant_store.search_similar("статья 12", [0.1], limit=3)
    assert client.query_calls == 2
    assert await cache.get_index_version() == "0"
    assert broken.store == {}


@pytest.mark.asyncio
async def test_cache_disabled_skips_redis(fake_redis, monkeypatch) -> None:
    monkeypatch.setattr(settings, "cache_enabled", False)
    embed_calls: list = []
    _patch_embed_http(monkeypatch, embed_calls)
    client = _patch_qdrant(monkeypatch)

    await embeddings.embed_texts(["one"])
    await embeddings.embed_texts(["one"])
    await qdrant_store.search_similar("статья 12", [0.1], limit=3)
    await qdrant_store.search_similar("статья 12", [0.1], limit=3)

    assert len(embed_calls) == 2
    assert client.query_calls == 2
    assert fake_redis.store == {}


@pytest.mark.asyncio
async def test_document_delete_bumps_index_version(monkeypatch) -> None:
    from app.api.v1 import documents
    from app.models.document import Document
    from app.models.enums import DocumentStatus

    document = Document(
        id=uuid.uuid4(),
        filename="doc.pdf",
        storage_key="k/doc.pdf",
        file_hash="h",
        size_bytes=1,
        mime_type="application/pdf",
        status=DocumentStatus.ready,
        uploaded_by=uuid.uuid4(),
    )

    class FakeResult:
        def scalar_one_or_none(self):
            return document

    class FakeDb:
        async def execute(self, _statement):
            return FakeResult()

        async def delete(self, _instance):
            return None

        async def commit(self):
            return None

    bumped = []

    async def fake_bump():
        bumped.append(True)

    async def fake_delete_vectors(_document_id):
        return None

    def fake_delete_file(_storage_key):
        return None

    async def fake_lock(_document_id):
        return object()

    async def fake_release(_lock, _document_id):
        return None

    monkeypatch.setattr(documents, "lock_document_for_delete", fake_lock)
    monkeypatch.setattr(documents, "release_document_lock", fake_release)
    monkeypatch.setattr(documents, "bump_index_version", fake_bump)
    monkeypatch.setattr(documents.qdrant_store, "delete_by_document_id", fake_delete_vectors)
    monkeypatch.setattr(documents.minio_storage, "delete_file", fake_delete_file)

    await documents.delete_document(document.id, db=FakeDb(), _=None)

    assert bumped == [True]


@pytest.mark.asyncio
async def test_indexer_ready_bumps_index_version(monkeypatch) -> None:
    from app.models.document import Document
    from app.models.enums import DocumentStatus
    from app.workers import indexer

    from tests.conftest import StatementSession

    doc = Document(
        id=uuid.uuid4(),
        filename="doc.pdf",
        storage_key="k/doc.pdf",
        file_hash=uuid.uuid4().hex,
        size_bytes=1,
        mime_type="application/pdf",
        status=DocumentStatus.pending,
        uploaded_by=uuid.uuid4(),
    )
    db = StatementSession({Document: [doc]})
    bumped = []

    async def fake_index(_db, _document):
        return 1

    async def fake_bump():
        bumped.append(True)

    monkeypatch.setattr(indexer, "AsyncSessionLocal", lambda: db)
    monkeypatch.setattr(indexer, "_try_advisory_lock", AsyncMockLock())
    monkeypatch.setattr(indexer, "_release_advisory_lock", AsyncMockRelease())
    monkeypatch.setattr(indexer, "index_document", fake_index)
    monkeypatch.setattr(indexer, "bump_index_version", fake_bump)

    await indexer.process_document_async(str(doc.id))

    assert doc.status == DocumentStatus.ready
    assert bumped == [True]


class AsyncMockLock:
    async def __call__(self, _document_id):
        return object()


class AsyncMockRelease:
    async def __call__(self, _conn, _document_id):
        return None

import hashlib
import uuid
from types import SimpleNamespace

import pytest
from app.core.config import settings
from app.models.chat import Message
from app.models.chunk import DocumentChunk
from app.models.citation import Citation
from app.models.document import Document
from app.models.document_index_status import DocumentIndexStatus
from app.models.user import User
from app.services import embeddings, indexing, qdrant_store
from app.services.chunking import TextChunk
from app.services.text_extract import ExtractedPage
from qdrant_client import models
from sqlalchemy import Delete


def test_model_indexes_and_uploaded_by_fk_match_migrations() -> None:
    assert {i.name for i in Citation.__table__.indexes} == {
        "idx_citations_message",
        "idx_citations_chunk",
        "idx_citations_document",
    }
    assert "idx_chunks_content_hash" in {i.name for i in DocumentChunk.__table__.indexes}
    assert "idx_documents_doc_date" in {i.name for i in Document.__table__.indexes}
    assert "ix_messages_chat_id" not in {i.name for i in Message.__table__.indexes}
    email_indexes = [i for i in User.__table__.indexes if i.name == "ix_users_email"]
    assert len(email_indexes) == 1 and email_indexes[0].unique is True
    uploaded_by = Document.__table__.c.uploaded_by
    assert uploaded_by.nullable is True
    foreign_keys = list(uploaded_by.foreign_keys)
    assert foreign_keys and all(fk.ondelete == "SET NULL" for fk in foreign_keys)


def _chunk_row(document_id: uuid.UUID, index: int, content: str) -> DocumentChunk:
    chunk_id = uuid.uuid4()
    return DocumentChunk(
        id=chunk_id,
        document_id=document_id,
        chunk_index=index,
        content=content,
        content_hash="0" * 64,
        token_count=1,
        qdrant_point_id=chunk_id,
        embedding_model="old-model",
    )


def _hybrid_collection_info():
    from qdrant_client import models

    return SimpleNamespace(
        config=SimpleNamespace(
            params=SimpleNamespace(
                vectors={
                    "dense": models.VectorParams(
                        size=settings.embedding_dimensions, distance=models.Distance.COSINE
                    )
                },
                sparse_vectors={"bm25": models.SparseVectorParams(modifier=models.Modifier.IDF)},
            )
        )
    )


class FakeQdrantClient:
    def __init__(self, events: list[str], *, exists: bool = True, info=None) -> None:
        self.events = events
        self.exists = exists
        self.info = info or _hybrid_collection_info()
        self.points: list = []
        self.deleted: list[str] = []
        self.stored: dict = {}
        self.collection_exists_calls = 0
        self.created_collections: list[dict] = []
        self.payload_indexes: list[tuple[str, object]] = []
        self.query_calls: list[dict] = []

    async def collection_exists(self, _name: str) -> bool:
        self.collection_exists_calls += 1
        return self.exists

    async def get_collection(self, _name: str):
        return self.info

    async def create_collection(self, **kwargs) -> None:
        self.created_collections.append(kwargs)
        self.exists = True

    async def create_payload_index(self, *, collection_name: str, field_name: str, field_schema):
        self.payload_indexes.append((field_name, field_schema))

    async def upsert(self, *, collection_name: str, points: list) -> None:
        self.events.append("upsert")
        self.points.extend(points)
        for point in points:
            self.stored[str(point.id)] = point

    async def delete(self, *, collection_name: str, points_selector) -> None:
        self.events.append("delete-points")
        self.deleted.extend(points_selector.points)
        for point_id in points_selector.points:
            self.stored.pop(str(point_id), None)

    async def retrieve(self, *, collection_name: str, ids: list, **_kwargs) -> list:
        return [self.stored[str(i)] for i in ids if str(i) in self.stored]

    async def query_points(self, **kwargs) -> SimpleNamespace:
        self.query_calls.append(kwargs)
        return SimpleNamespace(points=[])


class FakeResult:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def scalars(self) -> "FakeResult":
        return self

    def all(self) -> list:
        return list(self._rows)


class FakeSession:
    def __init__(
        self,
        rows: list,
        events: list[str],
        *,
        fail_flush: bool = False,
        status_rows: list | None = None,
    ) -> None:
        self.rows = rows
        self.events = events
        self.fail_flush = fail_flush
        self.status_rows = status_rows or []
        self.added: list[DocumentChunk] = []
        self.status_added: list = []
        self.deletes: list = []

    async def execute(self, statement):
        if isinstance(statement, Delete):
            self.events.append("delete-rows")
            self.deletes.append(statement)
            return FakeResult([])
        entity = statement.column_descriptions[0]["entity"]
        if entity is DocumentIndexStatus:
            return FakeResult(self.status_rows)
        self.events.append("select")
        return FakeResult(self.rows)

    def add(self, row) -> None:
        if isinstance(row, DocumentChunk):
            self.events.append("add")
            self.added.append(row)
        else:
            self.status_added.append(row)

    async def flush(self) -> None:
        self.events.append("flush")
        if self.fail_flush:
            raise RuntimeError("db down")


def _seed_stored(client: FakeQdrantClient, rows: list) -> None:
    for row in rows:
        client.stored[str(row.id)] = SimpleNamespace(
            id=str(row.id),
            vector={"dense": [0.9], "bm25": _sparse_vector()},
            payload={
                "document_id": str(row.document_id),
                "chunk_id": str(row.id),
                "chunk_index": row.chunk_index,
                "content": row.content,
            },
        )


def _sparse_vector():
    from qdrant_client import models

    return models.SparseVector(indices=[1, 2], values=[1.0, 1.0])


def _prepare_indexing(monkeypatch, client, *, chunks: list[str], fail_embed: bool = False):
    async def embed(texts: list[str]) -> list[list[float]]:
        if fail_embed:
            raise RuntimeError("1 vectors for 2 texts")
        return [[0.1] for _ in texts]

    async def embed_sparse(texts: list[str]) -> list:
        return [_sparse_vector() for _ in texts]

    monkeypatch.setattr(indexing, "embed_sparse_documents", embed_sparse)

    monkeypatch.setattr(indexing.minio_storage, "download_file", lambda _key: b"raw")
    monkeypatch.setattr(
        indexing, "extract_pages", lambda **_kwargs: [ExtractedPage(text="text", page_number=1)]
    )
    monkeypatch.setattr(
        indexing,
        "split_pages",
        lambda _pages: [
            TextChunk(content=chunk, page_number=1, char_start=0, char_end=len(chunk))
            for chunk in chunks
        ],
    )
    monkeypatch.setattr(indexing, "embed_texts", embed)
    monkeypatch.setattr(qdrant_store, "get_qdrant_client", lambda: client)


def _document(chunk_count=3):
    return SimpleNamespace(
        id=uuid.uuid4(),
        storage_key="k/file.txt",
        mime_type="text/plain",
        filename="file.txt",
        chunk_count=chunk_count,
        doc_type="law",
        doc_number="12",
        doc_date=None,
        jurisdiction="RU",
    )


@pytest.mark.asyncio
async def test_index_document_updates_rows_in_place_and_drops_stale_points(monkeypatch) -> None:
    document = _document()
    old_rows = [_chunk_row(document.id, index, f"old {index}") for index in range(3)]
    events: list[str] = []
    db = FakeSession(old_rows, events)
    client = FakeQdrantClient(events)
    _seed_stored(client, old_rows)
    _prepare_indexing(monkeypatch, client, chunks=["one", "two"])

    await indexing.index_document(db, document)

    # I5: the Qdrant point id itself (not only payload chunk_id) is the chunk row id.
    assert [point.id for point in client.points] == [str(old_rows[0].id), str(old_rows[1].id)]
    assert [point.payload["chunk_id"] for point in client.points] == [
        str(old_rows[0].id),
        str(old_rows[1].id),
    ]
    assert all(point.payload["document_id"] == str(document.id) for point in client.points)
    assert [point.payload["chunk_index"] for point in client.points] == [0, 1]
    assert [point.payload["content"] for point in client.points] == ["one", "two"]
    assert all(
        point.payload["embedding_model"] == settings.embedding_model for point in client.points
    )
    assert all(point.payload["sparse_model"] == settings.sparse_model for point in client.points)
    assert all(point.payload["doc_type"] == "law" for point in client.points)
    assert all(set(point.vector) == {"dense", "bm25"} for point in client.points)
    # Same rows, same ids: nothing is deleted and re-added.
    assert db.added == []
    assert old_rows[0].content == "one"
    assert old_rows[1].content == "two"
    # I8: content_hash is the sha256 of the stored content.
    assert old_rows[0].content_hash == hashlib.sha256(b"one").hexdigest()
    assert old_rows[1].content_hash == hashlib.sha256(b"two").hexdigest()
    assert old_rows[0].qdrant_point_id == old_rows[0].id
    assert old_rows[0].embedding_model == settings.embedding_model
    assert old_rows[0].page_number == 1
    assert old_rows[0].char_end == len(old_rows[0].content)
    assert document.chunk_count == 2
    (status_row,) = db.status_added
    assert status_row.qdrant_collection == settings.qdrant_collection
    assert status_row.embedding_model == settings.embedding_model
    assert status_row.sparse_model == settings.sparse_model
    assert status_row.is_current is True
    # Only the removed chunk's DB row and point go away.
    assert "chunk_index >=" in str(db.deletes[0])
    assert client.deleted == [str(old_rows[2].qdrant_point_id)]
    assert events == ["select", "upsert", "delete-rows", "flush", "delete-points"]


@pytest.mark.asyncio
async def test_index_document_restores_overwritten_vectors_when_db_write_fails(
    monkeypatch,
) -> None:
    document = _document(chunk_count=2)
    old_rows = [_chunk_row(document.id, index, f"old {index}") for index in range(2)]
    events: list[str] = []
    db = FakeSession(old_rows, events, fail_flush=True)
    client = FakeQdrantClient(events)
    _seed_stored(client, old_rows)
    _prepare_indexing(monkeypatch, client, chunks=["one", "two", "three"])

    with pytest.raises(RuntimeError, match="db down"):
        await indexing.index_document(db, document)

    (new_row,) = db.added
    assert new_row.chunk_index == 2
    assert new_row.id == new_row.qdrant_point_id
    # Only the vector created by this failed run is rolled back (deleted)...
    assert client.deleted == [str(new_row.id)]
    assert str(new_row.id) not in client.stored
    # ...and the in-place overwritten points are restored to their pre-run
    # vectors, so PG and Qdrant do not diverge (I7).
    assert client.stored[str(old_rows[0].id)].payload["content"] == "old 0"
    assert client.stored[str(old_rows[1].id)].payload["content"] == "old 1"
    assert set(client.stored[str(old_rows[0].id)].vector) == {"dense", "bm25"}
    assert set(client.stored[str(old_rows[1].id)].vector) == {"dense", "bm25"}
    assert document.chunk_count == 2


@pytest.mark.asyncio
async def test_index_document_writes_nothing_when_embeddings_fail(monkeypatch) -> None:
    document = _document(chunk_count=1)
    events: list[str] = []
    db = FakeSession([_chunk_row(document.id, 0, "old")], events)
    client = FakeQdrantClient(events)
    _prepare_indexing(monkeypatch, client, chunks=["one", "two"], fail_embed=True)

    with pytest.raises(RuntimeError, match="1 vectors for 2 texts"):
        await indexing.index_document(db, document)

    assert events == []
    assert client.points == []
    assert client.deleted == []


@pytest.mark.asyncio
async def test_mark_index_current_deactivates_other_collections(monkeypatch) -> None:
    # I9: exactly one current status per document after indexing.
    document = _document(chunk_count=0)
    current = DocumentIndexStatus(
        document_id=document.id,
        qdrant_collection=settings.qdrant_collection,
        embedding_model="old-model",
        sparse_model="old-sparse",
        chunk_count=9,
        is_current=True,
    )
    stale = DocumentIndexStatus(
        document_id=document.id,
        qdrant_collection="document_chunks_old",
        embedding_model="old-model",
        sparse_model="old-sparse",
        chunk_count=7,
        is_current=True,
    )
    events: list[str] = []
    db = FakeSession([], events, status_rows=[current, stale])
    client = FakeQdrantClient(events)
    _prepare_indexing(monkeypatch, client, chunks=["one"])

    await indexing.index_document(db, document)

    assert stale.is_current is False
    assert current.is_current is True
    assert current.chunk_count == 1
    assert current.embedding_model == settings.embedding_model
    assert current.sparse_model == settings.sparse_model
    assert db.status_added == []


@pytest.mark.asyncio
async def test_search_similar_ensures_collection_once_per_process(monkeypatch) -> None:
    client = FakeQdrantClient([])
    monkeypatch.setattr(qdrant_store, "get_qdrant_client", lambda: client)
    monkeypatch.setattr(qdrant_store, "_ensure_done", False)

    async def embed_query(_text: str):
        return _sparse_vector()

    monkeypatch.setattr(qdrant_store, "embed_sparse_query", embed_query)

    await qdrant_store.search_similar("question", [0.1])
    await qdrant_store.search_similar("question", [0.1])

    assert client.collection_exists_calls == 1


@pytest.mark.asyncio
async def test_upsert_chunks_success_point_id_equals_chunk_id(monkeypatch) -> None:
    # I5 on the success path: PointStruct.id == chunk_id == payload chunk_id.
    client = FakeQdrantClient([])
    monkeypatch.setattr(qdrant_store, "get_qdrant_client", lambda: client)
    document_id = uuid.uuid4()
    ids = [uuid.uuid4(), uuid.uuid4()]

    await qdrant_store.upsert_chunks(
        document_id=document_id,
        chunk_ids=ids,
        contents=["alpha", "beta"],
        embeddings=[[0.1], [0.2]],
        chunk_indexes=[0, 1],
        embedding_model=settings.embedding_model,
        sparse_model=settings.sparse_model,
        sparse_vectors=[_sparse_vector(), _sparse_vector()],
        document_metadata={"doc_type": "law", "doc_number": None},
    )

    assert [str(p.id) for p in client.points] == [str(i) for i in ids]
    assert [p.payload["chunk_id"] for p in client.points] == [str(i) for i in ids]
    assert all(p.payload["document_id"] == str(document_id) for p in client.points)
    assert [p.payload["chunk_index"] for p in client.points] == [0, 1]
    assert [p.payload["content"] for p in client.points] == ["alpha", "beta"]
    assert all(set(p.vector) == {"dense", "bm25"} for p in client.points)
    assert all(isinstance(p.vector["bm25"], models.SparseVector) for p in client.points)
    assert all(p.payload["embedding_model"] == settings.embedding_model for p in client.points)
    assert all(p.payload["sparse_model"] == settings.sparse_model for p in client.points)
    assert all(p.payload["doc_type"] == "law" for p in client.points)
    assert all("doc_number" not in p.payload for p in client.points)


def _embed_client(monkeypatch, *, data=None, fail_status=False, key="test-key", captured=None):
    class FakeResponse:
        def raise_for_status(self) -> None:
            if fail_status:
                raise RuntimeError("HTTP 500")

        def json(self) -> dict:
            return {"data": data if data is not None else []}

    class FakeClient:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc) -> bool:
            return False

        async def post(self, url, **kwargs):
            if captured is not None:
                captured["url"] = url
                captured["headers"] = kwargs.get("headers", {})
            return FakeResponse()

    monkeypatch.setattr(embeddings.settings, "llm_api_key", key)
    monkeypatch.setattr(embeddings.settings, "embedding_api_base", "")
    monkeypatch.setattr(embeddings.settings, "embedding_api_key", "")
    # Unit test of the HTTP layer: cache would hide repeated texts across tests.
    monkeypatch.setattr(embeddings.settings, "cache_enabled", False)
    monkeypatch.setattr(embeddings, "httpx", SimpleNamespace(AsyncClient=FakeClient))


@pytest.mark.asyncio
async def test_embed_texts_rejects_partial_response(monkeypatch) -> None:
    _embed_client(monkeypatch, data=[{"index": 0, "embedding": [0.1]}])

    with pytest.raises(RuntimeError, match="1 vectors for 2 texts"):
        await embeddings.embed_texts(["one", "two"])


@pytest.mark.asyncio
async def test_embed_texts_empty_input_returns_empty_without_http(monkeypatch) -> None:
    _embed_client(monkeypatch, key="")
    assert await embeddings.embed_texts([]) == []


@pytest.mark.asyncio
async def test_embed_texts_without_api_key_raises(monkeypatch) -> None:
    _embed_client(monkeypatch, key="")
    with pytest.raises(RuntimeError, match="LLM_API_KEY"):
        await embeddings.embed_texts(["one"])


@pytest.mark.asyncio
async def test_embed_texts_http_error_propagates(monkeypatch) -> None:
    _embed_client(monkeypatch, fail_status=True)
    with pytest.raises(RuntimeError, match="HTTP 500"):
        await embeddings.embed_texts(["one"])


@pytest.mark.asyncio
async def test_embed_texts_orders_vectors_by_index(monkeypatch) -> None:
    # Response items arrive reversed; output must follow the input order.
    _embed_client(
        monkeypatch,
        data=[
            {"index": 1, "embedding": [0.2]},
            {"index": 0, "embedding": [0.1]},
        ],
    )
    assert await embeddings.embed_texts(["one", "two"]) == [[0.1], [0.2]]


@pytest.mark.asyncio
async def test_embed_texts_uses_embedding_override_when_set(monkeypatch) -> None:
    captured: dict = {}
    _embed_client(
        monkeypatch,
        data=[{"index": 0, "embedding": [0.1]}],
        key="chat-key",
        captured=captured,
    )
    monkeypatch.setattr(embeddings.settings, "llm_api_base", "http://chat-llm/v1")
    monkeypatch.setattr(embeddings.settings, "embedding_api_base", "http://embed-llm/v1")
    monkeypatch.setattr(embeddings.settings, "embedding_api_key", "embed-key")

    await embeddings.embed_texts(["one"])

    assert captured["url"] == "http://embed-llm/v1/embeddings"
    assert captured["headers"]["Authorization"] == "Bearer embed-key"


@pytest.mark.asyncio
async def test_embed_texts_falls_back_to_llm_settings(monkeypatch) -> None:
    captured: dict = {}
    _embed_client(
        monkeypatch,
        data=[{"index": 0, "embedding": [0.1]}],
        key="chat-key",
        captured=captured,
    )
    monkeypatch.setattr(embeddings.settings, "llm_api_base", "http://chat-llm/v1")

    await embeddings.embed_texts(["one"])

    assert captured["url"] == "http://chat-llm/v1/embeddings"
    assert captured["headers"]["Authorization"] == "Bearer chat-key"


@pytest.mark.asyncio
async def test_upsert_chunks_rejects_mismatched_lengths() -> None:
    with pytest.raises(ValueError, match="equal lengths"):
        await qdrant_store.upsert_chunks(
            document_id=uuid.uuid4(),
            chunk_ids=[uuid.uuid4(), uuid.uuid4()],
            contents=["a", "b"],
            embeddings=[[0.1]],
            chunk_indexes=[0, 1],
            embedding_model=settings.embedding_model,
            sparse_model=settings.sparse_model,
            sparse_vectors=[_sparse_vector(), _sparse_vector()],
        )


@pytest.mark.asyncio
async def test_index_document_restore_failure_does_not_mask_db_error(monkeypatch) -> None:
    # If restoring overwritten vectors itself fails, the original DB error
    # still propagates (and new points are still cleaned up).
    document = _document(chunk_count=2)
    old_rows = [_chunk_row(document.id, index, f"old {index}") for index in range(2)]
    events: list[str] = []
    db = FakeSession(old_rows, events, fail_flush=True)
    client = FakeQdrantClient(events)
    _seed_stored(client, old_rows)
    _prepare_indexing(monkeypatch, client, chunks=["one", "two", "three"])

    async def failing_restore(_points) -> None:
        raise ConnectionError("qdrant restore down")

    monkeypatch.setattr(qdrant_store, "restore_points", failing_restore)

    with pytest.raises(RuntimeError, match="db down"):
        await indexing.index_document(db, document)

    (new_row,) = db.added
    assert client.deleted == [str(new_row.id)]


@pytest.mark.asyncio
async def test_index_document_rollback_delete_failure_still_restores_and_raises_db_error(
    monkeypatch,
) -> None:
    # Review finding: delete_points failing during rollback must not skip
    # restore_points nor mask the original DB error.
    document = _document(chunk_count=2)
    old_rows = [_chunk_row(document.id, index, f"old {index}") for index in range(2)]
    events: list[str] = []
    db = FakeSession(old_rows, events, fail_flush=True)
    client = FakeQdrantClient(events)
    _seed_stored(client, old_rows)
    _prepare_indexing(monkeypatch, client, chunks=["one", "two", "three"])

    async def failing_delete(_point_ids) -> None:
        raise ConnectionError("qdrant delete down")

    monkeypatch.setattr(qdrant_store, "delete_points", failing_delete)

    with pytest.raises(RuntimeError, match="db down"):
        await indexing.index_document(db, document)

    assert client.stored[str(old_rows[0].id)].payload["content"] == "old 0"
    assert client.stored[str(old_rows[1].id)].payload["content"] == "old 1"
    assert set(client.stored[str(old_rows[0].id)].vector) == {"dense", "bm25"}
    assert set(client.stored[str(old_rows[1].id)].vector) == {"dense", "bm25"}


@pytest.mark.asyncio
async def test_index_document_rollback_deletes_overwritten_point_that_was_missing(
    monkeypatch,
) -> None:
    # Review finding: PG row exists but its Qdrant point was already missing;
    # rollback must delete the point this run created at that id.
    document = _document(chunk_count=2)
    old_rows = [_chunk_row(document.id, index, f"old {index}") for index in range(2)]
    events: list[str] = []
    db = FakeSession(old_rows, events, fail_flush=True)
    client = FakeQdrantClient(events)
    _seed_stored(client, old_rows[:1])  # old_rows[1] point missing in Qdrant
    _prepare_indexing(monkeypatch, client, chunks=["one", "two"])

    with pytest.raises(RuntimeError, match="db down"):
        await indexing.index_document(db, document)

    assert client.stored[str(old_rows[0].id)].payload["content"] == "old 0"
    assert str(old_rows[1].id) not in client.stored
    assert client.deleted == [str(old_rows[1].id)]


@pytest.mark.asyncio
async def test_index_document_stale_delete_failure_restores_pre_run_vectors(monkeypatch) -> None:
    document = _document(chunk_count=3)
    old_rows = [_chunk_row(document.id, index, f"old {index}") for index in range(3)]
    events: list[str] = []
    db = FakeSession(old_rows, events)
    client = FakeQdrantClient(events)
    _seed_stored(client, old_rows)
    _prepare_indexing(monkeypatch, client, chunks=["one", "two"])

    removed: list[str] = []

    async def failing_delete(point_ids) -> None:
        # Delete lands partially before the failure; rollback must restore the stale point.
        for point_id in point_ids:
            removed.append(str(point_id))
            client.stored.pop(str(point_id), None)
        raise ConnectionError("qdrant delete down")

    monkeypatch.setattr(qdrant_store, "delete_points", failing_delete)

    with pytest.raises(ConnectionError, match="qdrant delete down"):
        await indexing.index_document(db, document)

    assert removed == [str(old_rows[2].id)]
    for index, row in enumerate(old_rows):
        assert client.stored[str(row.id)].payload["content"] == f"old {index}"


@pytest.mark.asyncio
async def test_ensure_collection_accepts_conflict_from_concurrent_creator(monkeypatch) -> None:
    from qdrant_client.http.exceptions import UnexpectedResponse

    client = FakeQdrantClient([], exists=False)

    async def create_conflict(**_kwargs) -> None:
        raise UnexpectedResponse(409, "Conflict", b"", {})

    client.create_collection = create_conflict
    monkeypatch.setattr(qdrant_store, "get_qdrant_client", lambda: client)

    await qdrant_store.ensure_collection()

    assert [field for field, _ in client.payload_indexes] == [
        "document_id",
        "embedding_model",
        "sparse_model",
    ]


@pytest.mark.asyncio
async def test_snapshot_points_ensures_collection_first(monkeypatch) -> None:
    client = FakeQdrantClient([])
    monkeypatch.setattr(qdrant_store, "get_qdrant_client", lambda: client)
    result = await qdrant_store.snapshot_points([uuid.uuid4()])
    assert result == []
    assert client.collection_exists_calls >= 1


@pytest.mark.asyncio
async def test_ensure_collection_creates_dense_and_bm25_with_payload_indexes(monkeypatch) -> None:
    client = FakeQdrantClient([], exists=False)
    monkeypatch.setattr(qdrant_store, "get_qdrant_client", lambda: client)

    await qdrant_store.ensure_collection()

    (created,) = client.created_collections
    assert set(created["vectors_config"]) == {"dense"}
    assert created["vectors_config"]["dense"].size == settings.embedding_dimensions
    assert created["vectors_config"]["dense"].distance == models.Distance.COSINE
    assert set(created["sparse_vectors_config"]) == {"bm25"}
    assert created["sparse_vectors_config"]["bm25"].modifier == models.Modifier.IDF
    assert [field for field, _ in client.payload_indexes] == [
        "document_id",
        "embedding_model",
        "sparse_model",
    ]
    assert all(schema == models.PayloadSchemaType.KEYWORD for _, schema in client.payload_indexes)


@pytest.mark.asyncio
async def test_ensure_collection_rejects_legacy_dense_only_schema(monkeypatch) -> None:
    legacy_info = SimpleNamespace(
        config=SimpleNamespace(
            params=SimpleNamespace(
                vectors=models.VectorParams(size=3, distance=models.Distance.COSINE),
                sparse_vectors=None,
            )
        )
    )
    client = FakeQdrantClient([], exists=True, info=legacy_info)
    monkeypatch.setattr(qdrant_store, "get_qdrant_client", lambda: client)

    with pytest.raises(
        RuntimeError,
        match="Legacy Qdrant collection schema; drop or rename the collection and reindex",
    ):
        await qdrant_store.ensure_collection()


@pytest.mark.asyncio
async def test_collection_schema_problem_reports_missing_and_dimension_mismatch(
    monkeypatch,
) -> None:
    client = FakeQdrantClient([], exists=False)
    monkeypatch.setattr(qdrant_store, "get_qdrant_client", lambda: client)
    assert await qdrant_store.collection_schema_problem() == "collection does not exist"

    wrong_size = SimpleNamespace(
        config=SimpleNamespace(
            params=SimpleNamespace(
                vectors={"dense": models.VectorParams(size=3, distance=models.Distance.COSINE)},
                sparse_vectors={"bm25": models.SparseVectorParams(modifier=models.Modifier.IDF)},
            )
        )
    )
    client = FakeQdrantClient([], exists=True, info=wrong_size)
    monkeypatch.setattr(qdrant_store, "get_qdrant_client", lambda: client)
    problem = await qdrant_store.collection_schema_problem()
    assert problem is not None
    assert "dense vector size 3" in problem


@pytest.mark.asyncio
async def test_startup_warns_on_legacy_collection_schema(monkeypatch, caplog) -> None:
    legacy_info = SimpleNamespace(
        config=SimpleNamespace(
            params=SimpleNamespace(
                vectors=models.VectorParams(size=3, distance=models.Distance.COSINE),
                sparse_vectors=None,
            )
        )
    )
    client = FakeQdrantClient([], exists=True, info=legacy_info)
    monkeypatch.setattr(qdrant_store, "get_qdrant_client", lambda: client)

    with caplog.at_level("WARNING", logger=qdrant_store.logger.name):
        await qdrant_store.warn_if_collection_schema_is_legacy()

    assert "Legacy Qdrant collection schema" in caplog.text


@pytest.mark.asyncio
async def test_search_similar_uses_dense_and_sparse_prefetch_with_rrf_and_filters(
    monkeypatch,
) -> None:
    client = FakeQdrantClient([])
    monkeypatch.setattr(qdrant_store, "get_qdrant_client", lambda: client)
    monkeypatch.setattr(qdrant_store, "_ensure_done", True)

    async def embed_query(text: str):
        assert text == "query text"
        return _sparse_vector()

    monkeypatch.setattr(qdrant_store, "embed_sparse_query", embed_query)
    document_id = uuid.uuid4()

    await qdrant_store.search_similar(
        "query text", [0.1, 0.2, 0.3], limit=5, document_id=document_id
    )

    (call,) = client.query_calls
    assert isinstance(call["query"], models.FusionQuery)
    assert call["query"].fusion == models.Fusion.RRF
    assert call["limit"] == 5
    assert call["with_payload"] is True
    prefetches = call["prefetch"]
    assert [prefetch.using for prefetch in prefetches] == ["dense", "bm25"]
    assert prefetches[0].query == [0.1, 0.2, 0.3]
    assert isinstance(prefetches[1].query, models.SparseVector)
    assert all(prefetch.limit == 20 for prefetch in prefetches)
    for prefetch in prefetches:
        conditions = {condition.key: condition.match.value for condition in prefetch.filter.must}
        assert conditions == {
            "embedding_model": settings.embedding_model,
            "sparse_model": settings.sparse_model,
            "document_id": str(document_id),
        }


@pytest.mark.asyncio
async def test_mark_index_current_across_collections_clears_old_and_writes_sparse_model(
    monkeypatch,
) -> None:
    document = _document(chunk_count=0)
    old_collection_row = DocumentIndexStatus(
        document_id=document.id,
        qdrant_collection="document_chunks_old",
        embedding_model="old-model",
        sparse_model=None,
        chunk_count=9,
        is_current=True,
    )
    events: list[str] = []
    db = FakeSession([], events, status_rows=[old_collection_row])
    client = FakeQdrantClient(events)
    _prepare_indexing(monkeypatch, client, chunks=["one"])

    await indexing.index_document(db, document)

    assert old_collection_row.is_current is False
    (new_row,) = db.status_added
    assert new_row.qdrant_collection == settings.qdrant_collection
    assert new_row.embedding_model == settings.embedding_model
    assert new_row.sparse_model == settings.sparse_model
    assert new_row.is_current is True

from types import SimpleNamespace

import numpy as np
import pytest
from app.core.config import settings
from app.services import sparse_embeddings
from qdrant_client import models


class FakeSparseTextEmbedding:
    instances: list["FakeSparseTextEmbedding"] = []

    def __init__(self, *, model_name: str, language: str) -> None:
        self.model_name = model_name
        self.language = language
        self.embed_calls: list[list[str]] = []
        self.query_calls: list[str] = []
        FakeSparseTextEmbedding.instances.append(self)

    def embed(self, texts):
        self.embed_calls.append(list(texts))
        return [
            SimpleNamespace(indices=np.array([1, 2]), values=np.array([0.5, 0.25])) for _ in texts
        ]

    def query_embed(self, text):
        self.query_calls.append(text)
        return [SimpleNamespace(indices=np.array([3]), values=np.array([1.0]))]


@pytest.fixture
def fake_model(monkeypatch):
    FakeSparseTextEmbedding.instances.clear()
    sparse_embeddings._get_model.cache_clear()
    monkeypatch.setattr(sparse_embeddings, "SparseTextEmbedding", FakeSparseTextEmbedding)
    yield
    sparse_embeddings._get_model.cache_clear()


@pytest.mark.asyncio
async def test_sparse_documents_use_settings_model_and_language(fake_model) -> None:
    result = await sparse_embeddings.embed_sparse_documents(["первый", "второй"])

    assert len(FakeSparseTextEmbedding.instances) == 1
    model = FakeSparseTextEmbedding.instances[0]
    assert model.model_name == settings.sparse_model == "Qdrant/bm25"
    assert model.language == settings.sparse_language == "russian"
    assert model.embed_calls == [["первый", "второй"]]
    assert len(result) == 2
    assert all(isinstance(vector, models.SparseVector) for vector in result)
    assert list(result[0].indices) == [1, 2]
    assert list(result[0].values) == [0.5, 0.25]


@pytest.mark.asyncio
async def test_sparse_query_returns_sparse_vector(fake_model) -> None:
    vector = await sparse_embeddings.embed_sparse_query("статья 12")

    assert isinstance(vector, models.SparseVector)
    assert list(vector.indices) == [3]
    assert list(vector.values) == [1.0]
    assert FakeSparseTextEmbedding.instances[0].query_calls == ["статья 12"]


@pytest.mark.asyncio
async def test_sparse_documents_empty_input_returns_empty(fake_model) -> None:
    assert await sparse_embeddings.embed_sparse_documents([]) == []
    assert FakeSparseTextEmbedding.instances == []


def test_russian_word_forms_stem_with_russian_stemmer() -> None:
    # BM25 tokenizes to stemmed tokens: Russian word forms of one word must
    # collapse to the same stem, which the Russian Snowball stemmer does and
    # the English default does not.
    from fastembed.sparse.bm25 import Bm25
    from py_rust_stemmers import SnowballStemmer

    def make_bm25(language: str) -> Bm25:
        model = Bm25.__new__(Bm25)
        model.punctuation = set()
        model.stopwords = set()
        model.stemmer = SnowballStemmer(language)
        return model

    russian = make_bm25("russian")
    english = make_bm25("english")
    assert russian.stemmer.stem_word("статья") == russian.stemmer.stem_word("статьи")
    assert russian.stemmer.stem_word("оплата") == russian.stemmer.stem_word("оплаты")
    assert english.stemmer.stem_word("статья") != english.stemmer.stem_word("статьи")

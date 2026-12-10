"""VectorStoreProvider 单测：唯一入口行为。"""

import chromadb
from chromadb.config import Settings as ChromaSettings
import pytest

from src.rag.store_provider import (
    VectorStoreProvider,
    get_store_provider,
    reset_store_provider,
)


@pytest.fixture
def provider(tmp_path):
    p = VectorStoreProvider(str(tmp_path / "chroma"))
    yield p
    reset_store_provider()


def test_client_reused(provider):
    """同一 provider 只建一个 PersistentClient（不重复开句柄）。"""
    c1 = provider.client
    c2 = provider.client
    assert c1 is c2


def test_store_shares_client(provider):
    """不同集合的 store 共享同一个底层 client。"""
    a = provider.store("kb_a")
    b = provider.store("kb_b")
    assert a is not b
    assert a.client is b.client
    assert a.client is provider.client


def test_get_store_provider_per_dir(tmp_path):
    """按目录缓存：同目录同实例，不同目录不同实例。"""
    reset_store_provider()
    d1 = str(tmp_path / "a")
    d2 = str(tmp_path / "b")
    assert get_store_provider(d1) is get_store_provider(d1)
    assert get_store_provider(d1) is not get_store_provider(d2)
    reset_store_provider()


def test_collection_ops(provider):
    """存在性/条数/删除。"""
    provider.client.get_or_create_collection("kb_x", metadata={"hnsw:space": "cosine"})
    assert provider.collection_exists("kb_x")
    assert provider.count("kb_x") == 0
    assert provider.count("no_such") == -1
    provider.delete_collection("kb_x")
    assert not provider.collection_exists("kb_x")


def test_store_matches_manual_client(provider, tmp_path):
    """经 provider 写入的数据，用独立 client 能读到（证明同目录落盘一致）。"""
    store = provider.store("kb_y")
    store.collection.add(ids=["x1"], documents=["hello"], embeddings=[[1.0, 0.0]])
    client = chromadb.PersistentClient(
        path=provider.persist_dir,
        settings=ChromaSettings(anonymized_telemetry=False, allow_reset=True),
    )
    assert client.get_collection("kb_y").count() == 1

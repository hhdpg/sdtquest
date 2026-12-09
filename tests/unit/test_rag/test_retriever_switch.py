"""HybridRetriever 集合热切换（blue-green）单测。

用真实临时 Chroma 库验证：
- 切到新集合后立即能搜到新卡；
- 旧集合磁盘数据保留（可切回）；
- 进程内只保留一个活跃 store（不因多次切换堆积）。
"""

import chromadb
import pytest
from chromadb.config import Settings as ChromaSettings

from src.rag.retriever import HybridRetriever


def _client(path: str):
    """与生产 ChromaVectorStore 相同的 settings，避免同路径 settings 冲突。"""
    return chromadb.PersistentClient(
        path=path,
        settings=ChromaSettings(anonymized_telemetry=False, allow_reset=True),
    )


class FakeManager:
    """最小化的 provider_manager：只提供 collection 名和热切换。"""

    def __init__(self, collection: str):
        self._coll = collection
        self.embedding = object()
        self.embedding_provider = "local"

    @property
    def collection(self) -> str:
        return self._coll

    def set_active_collection(self, collection: str, provider=None) -> None:
        self._coll = collection


@pytest.fixture
def chroma_dir(tmp_path):
    return str(tmp_path / "chroma")


def _seed(chroma_dir: str, name: str, doc: str, vec: list[float]) -> None:
    client = _client(chroma_dir)
    col = client.get_or_create_collection(name, metadata={"hnsw:space": "cosine"})
    col.add(ids=[f"{name}-1"], documents=[doc], embeddings=[vec])


def _query_count(chroma_dir: str, name: str) -> int:
    client = _client(chroma_dir)
    return client.get_collection(name).count()


def test_switch_sees_new_collection(chroma_dir) -> None:
    import src.rag.vectorstore as vs_mod

    # 让检索器里的 store 用同一临时目录
    orig = vs_mod.ChromaVectorStore.__init__

    def _init(self, persist_dir=None, collection_name=None):
        orig(self, persist_dir=chroma_dir, collection_name=collection_name)

    vs_mod.ChromaVectorStore.__init__ = _init  # type: ignore[method-assign]
    try:
        _seed(chroma_dir, "kb__v1", "旧卡内容", [1.0, 0.0, 0.0])
        _seed(chroma_dir, "kb__v2", "新卡内容", [0.0, 1.0, 0.0])

        manager = FakeManager("kb__v1")
        retriever = HybridRetriever(provider_manager=manager)

        # 初始用 v1
        v1_store = retriever.vectorstore
        assert v1_store.collection_name == "kb__v1"

        # 热切换到 v2
        retriever.switch_collection("kb__v2")
        v2_store = retriever.vectorstore
        assert v2_store.collection_name == "kb__v2"
        # 新集合能搜到新卡
        res = v2_store.collection.query(
            query_embeddings=[[0.0, 1.0, 0.0]], n_results=3,
        )
        assert res["ids"][0] == ["kb__v2-1"]

        # 旧集合磁盘数据仍在（可回滚）
        assert _query_count(chroma_dir, "kb__v1") == 1
    finally:
        vs_mod.ChromaVectorStore.__init__ = orig  # type: ignore[method-assign]


def test_store_not_accumulated(chroma_dir) -> None:
    """多次切换后，进程内只保留一个活跃 store（旧 store 被释放）。"""
    import src.rag.vectorstore as vs_mod

    orig = vs_mod.ChromaVectorStore.__init__

    def _init(self, persist_dir=None, collection_name=None):
        orig(self, persist_dir=chroma_dir, collection_name=collection_name)

    vs_mod.ChromaVectorStore.__init__ = _init  # type: ignore[method-assign]
    try:
        for i in range(1, 5):
            _seed(chroma_dir, f"kb__v{i}", f"卡{i}", [float(i), 0.0, 0.0])

        manager = FakeManager("kb__v1")
        retriever = HybridRetriever(provider_manager=manager)
        _ = retriever.vectorstore  # 加载 v1

        for i in range(2, 5):
            retriever.switch_collection(f"kb__v{i}")

        # 只有单引用，没有按名缓存的字典堆积
        assert not hasattr(retriever, "_provider_stores")
        assert retriever._active_store_name == "kb__v4"
        # 所有版本磁盘数据都还在（切过的不删）
        for i in range(1, 5):
            assert _query_count(chroma_dir, f"kb__v{i}") == 1
    finally:
        vs_mod.ChromaVectorStore.__init__ = orig  # type: ignore[method-assign]


def test_switch_without_manager_raises() -> None:
    retriever = HybridRetriever()  # 无 provider_manager
    with pytest.raises(RuntimeError):
        retriever.switch_collection("kb__v2")

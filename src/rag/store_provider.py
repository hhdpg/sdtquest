"""向量库唯一入口（VectorStoreProvider）。

为什么需要它
------------
此前向量库客户端在多处各自 new：检索器、集合运维、运营面板、管理接口、
LLM 状态探测……共 8 处直接构造 `chromadb.PersistentClient` 或
`ChromaVectorStore`。后果：

- 同一 persist_dir 被反复开客户端，重复占文件句柄/HNSW 句柄、撞 settings；
- 换向量库实现要改 8 处，漏一处就是线上行为不一致；
- 想在「取 store」处统一挂权限过滤/缓存，没有单点可挂。

这里把「同一个 persist_dir 只持有一个 PersistentClient、集合按名复用」
收敛到一处。所有生产代码都经 `get_store_provider()` 取 store，
不再自行 import chromadb。

设计取舍
--------
- **进程内单例**：`get_store_provider()` 返回同一实例；测试可
  `reset_store_provider()` 或直接构造新实例隔离。
- **不缓存旧 client 的兼容路径**：旧代码直接 new 的写法本轮已全部替换，
  不保留双路径。
"""

from __future__ import annotations

from pathlib import Path

import chromadb
from chromadb.config import Settings as ChromaSettings
from loguru import logger

from src.config import settings
from src.rag.vectorstore import ChromaVectorStore


class VectorStoreProvider:
    """按集合名缓存 ChromaVectorStore，共用同一个 PersistentClient。"""

    def __init__(self, persist_dir: str | None = None):
        """
        初始化。

        Args:
            persist_dir: 向量库目录，默认取配置
        """
        self.persist_dir = str(persist_dir or settings.CHROMA_PERSIST_DIR)
        Path(self.persist_dir).mkdir(parents=True, exist_ok=True)
        self._client = None

    @property
    def client(self):
        """懒加载的 PersistentClient（同一实例复用）。"""
        if self._client is None:
            self._client = chromadb.PersistentClient(
                path=self.persist_dir,
                settings=ChromaSettings(anonymized_telemetry=False, allow_reset=True),
            )
            logger.info("VectorStoreProvider 客户端已创建 | dir={}", self.persist_dir)
        return self._client

    def store(self, collection: str | None = None) -> ChromaVectorStore:
        """
        取指定集合的 store。

        只复用底层 PersistentClient（真正昂贵的是它：连接池/HNSW 句柄），
        store 对象按需新建——blue-green 切换时旧集合的 store 不会被长期缓存，
        与「进程内只保留一个活跃 store」的原有语义一致。

        Args:
            collection: 集合名，默认取配置的默认集合

        Returns:
            ChromaVectorStore（底层 client 共享）
        """
        name = collection or settings.CHROMA_COLLECTION
        return ChromaVectorStore(
            persist_dir=self.persist_dir,
            collection_name=name,
            client=self.client,
        )

    def list_collections(self) -> list[str]:
        """列出全部集合名（按名称排序）。"""
        return sorted(c.name for c in self.client.list_collections())

    def count(self, collection: str) -> int:
        """集合条数；集合不存在/读失败返回 -1（不抛，供探测/展示用）。"""
        try:
            return self.client.get_collection(collection).count()
        except Exception:
            return -1

    def collection_exists(self, collection: str) -> bool:
        """集合是否存在。"""
        return collection in self.list_collections()

    def delete_collection(self, collection: str) -> None:
        """删除集合（调用方负责活跃/默认集合保护）。

        Raises:
            Exception: 底层删除失败时上抛，由调用方包装成业务错误
        """
        self.client.delete_collection(collection)
        logger.info("集合已删除 | collection={}", collection)

    def refresh(self) -> None:
        """
        丢弃当前 PersistentClient，下次访问时按磁盘重建。

        为什么需要：新版集合通常由**另一个进程**（scripts/build_index.py）
        写入磁盘，而 Chroma 的 System 会把集合的 segment/元数据缓存进内存。
        本进程复用同一个 PersistentClient 时，查到一个「本进程从未打开过、
        刚被别的进程建出来」的集合会报
        ``Error creating hnsw segment reader: Nothing found on disk``——
        内存视图里没有这个 segment，它就不去磁盘找。

        切换集合（blue-green）前调用一次，让下一次 ``client``/``store`` 从
        磁盘重新加载元数据，即可看到外部进程新建的集合。旧 System 若仍有
        其它引用会被 Chroma 的 refcount/GC 处理；这里只负责让本 provider
        不再指向它。
        """
        was_open = self._client is not None
        self._client = None
        if was_open:
            # 清掉 Chroma 的全局 System 缓存：否则 PersistentClient 新建时
            # 会按同一 identifier 命中旧 System，等于没重建。
            try:
                from chromadb.api.shared_system_client import SharedSystemClient

                SharedSystemClient.clear_system_cache()
            except Exception as e:  # 仅清理优化，失败不影响正确性
                logger.debug("清理 Chroma System 缓存失败（忽略） | error={}", str(e))
            logger.info("向量库客户端已丢弃，下次访问将从磁盘重建 | dir={}", self.persist_dir)


_providers: dict[str, VectorStoreProvider] = {}


def get_store_provider(persist_dir: str | None = None) -> VectorStoreProvider:
    """
    获取向量库入口（按 persist_dir 缓存）。

    同一目录始终返回同一 provider（同一 PersistentClient），不同目录互不干扰
    ——便于测试/脚本用临时目录隔离，不会污染生产单例。

    Args:
        persist_dir: 向量库目录，默认取配置

    Returns:
        VectorStoreProvider
    """
    path = str(persist_dir or settings.CHROMA_PERSIST_DIR)
    provider = _providers.get(path)
    if provider is None:
        provider = VectorStoreProvider(path)
        _providers[path] = provider
    return provider


def reset_store_provider() -> None:
    """清空所有 provider 缓存（仅测试使用）。"""
    _providers.clear()

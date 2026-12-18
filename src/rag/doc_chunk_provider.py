"""原始文档 chunk 兜底集合的指针与 store 解析（P2-1）。

chunk 集合独立于 knowledge_base（蓝绿），指针存 data/active_doc_chunks.json；
未建过集合时返回 None，检索侧自动跳过兜底（不影响主链路）。
"""

from __future__ import annotations

import json
from pathlib import Path

from loguru import logger

from src.config import settings
from src.rag.kb_pointer import active_collection

DOC_CHUNK_POINTER_PATH = Path("data/active_doc_chunks.json")


def doc_chunk_collection(provider: str) -> str:
    """当前 provider 的 doc chunk 集合名（指针优先，缺省回退基础名）。"""
    return active_collection(
        provider, settings.RAG_DOC_CHUNK_COLLECTION, path=DOC_CHUNK_POINTER_PATH
    )


def get_doc_chunk_store(provider: str | None = None):
    """取文档 chunk 集合的 store；集合未建/读取失败返回 None。"""
    try:
        prov = provider or "local"
        name = doc_chunk_collection(prov)
        from src.rag.store_provider import get_store_provider

        return get_store_provider().store(name)
    except Exception as e:  # noqa: BLE001 —— 兜底缺失不影响主链路
        logger.debug("文档 chunk 集合不可用，跳过兜底 | error={}", str(e))
        return None


def set_doc_chunk_collection(provider: str, collection: str) -> None:
    """更新 chunk 集合指针（原子写）。"""
    import os

    DOC_CHUNK_POINTER_PATH.parent.mkdir(parents=True, exist_ok=True)
    data: dict = {}
    if DOC_CHUNK_POINTER_PATH.exists():
        try:
            raw = json.loads(DOC_CHUNK_POINTER_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
        except (json.JSONDecodeError, OSError):
            data = {}
    data[provider] = collection
    tmp = DOC_CHUNK_POINTER_PATH.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, DOC_CHUNK_POINTER_PATH)

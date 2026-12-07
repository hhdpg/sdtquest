"""兼容转发层：实现已迁移到 src/rag/card_loader.py。

保留本文件只为旧脚本/文档引用 `scripts.card_loader` 时仍可用。
新代码请直接 import `src.rag.card_loader`。
"""

from src.rag.card_loader import (
    TYPE_MAP,
    build_embedding_text,
    build_views,
    compute_fingerprint,
    load_cards,
    read_manifest,
    to_knowledge_item,
    write_manifest,
)

__all__ = [
    "TYPE_MAP",
    "build_embedding_text",
    "build_views",
    "compute_fingerprint",
    "load_cards",
    "read_manifest",
    "to_knowledge_item",
    "write_manifest",
]

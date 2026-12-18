"""精排工厂：按配置装配后端。

阶段 0 只提供 `rule`；`onnx` / `http` 在各自阶段实现后在此登记，
调用方（检索器）始终只写 `create_reranker(...)`，不感知具体实现。
"""

from __future__ import annotations

from typing import Callable

from loguru import logger

from src.rag.rerank.base import Reranker
from src.rag.rerank.rule import RuleReranker

# 已注册的后端名（阶段 2 追加 "http"）
SUPPORTED_BACKENDS: tuple[str, ...] = ("rule", "onnx")


def create_reranker(
    backend: str | None = None,
    corpus_provider: Callable[[], list[dict]] | None = None,
) -> Reranker:
    """
    创建精排器实例。

    Args:
        backend: 后端名；None 时取 `Settings.RERANKER_BACKEND`
        corpus_provider: 全库卡片提供者（规则后端用于 IDF 拟合）

    Returns:
        满足 `Reranker` 契约的实例

    Raises:
        ValueError: 后端不受支持（配置写错时尽早暴露）
    """
    from src.config import settings

    name = (backend or settings.RERANKER_BACKEND or "rule").strip().lower()

    if name == "rule":
        return RuleReranker(corpus_provider=corpus_provider)

    if name == "onnx":
        # 延迟导入：未装可选依赖 rerank 时，纯规则使用不受影响
        from src.rag.rerank.onnx import OnnxReranker

        return OnnxReranker(
            corpus_provider=corpus_provider,
            doc_max_chars=settings.RERANKER_DOC_MAX_CHARS,
            max_length=settings.RERANKER_MAX_LENGTH,
        )

    # 阶段 2 在此接入 http。未实现前明确报错，而非静默回退，
    # 避免配置写错后线上长期跑在非预期后端上。
    logger.error("未实现的精排后端 | backend={} | 可选={}", name, SUPPORTED_BACKENDS)
    raise ValueError(f"不支持的 reranker 后端: {name}（可选: {', '.join(SUPPORTED_BACKENDS)}）")

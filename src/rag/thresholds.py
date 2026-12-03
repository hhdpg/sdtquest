"""检索阈值单点实现。

「语义确认阈值」与「是否 GLM embedding」此前在 retriever 和 qa_service
各写一份，改一处漏一处。这里收敛为唯一实现，两处都委托调用。

阈值必须跟 **embedding** provider 走，而不是对话 provider——两者可能混搭
（对话 GLM + 本地 bge-m3），量纲不同，用错会误裁候选。
"""

from typing import Any

from src.config import settings


def is_glm_embedding(provider_manager: Any) -> bool:
    """
    当前检索是否走 GLM embedding。

    Args:
        provider_manager: 供应商管理器；为 None 时按本地 embedding 处理

    Returns:
        True 表示当前 embedding provider 为 glm
    """
    if provider_manager is None:
        return False
    # 优先 embedding_provider；老的/测试 mock 只设 current 时回退
    emb = getattr(provider_manager, "embedding_provider", None)
    if emb is None:
        emb = getattr(provider_manager, "current", "")
    return emb == "glm"


def dense_confirm_threshold(provider_manager: Any) -> float:
    """
    语义确认阈值：Dense 相似度达到该值即认为召回了相关卡。

    规则重排只看字面重合，口语换说法时会给 0 分；此时用 Dense 相似度
    兜底判断相关性。阈值按 provider 分别标定（向量分布不同）。

    Args:
        provider_manager: 供应商管理器；为 None 时按本地 embedding 处理

    Returns:
        当前 provider 下用于「语义确认」的余弦相似度阈值
    """
    return (
        settings.RAG_GLM_DENSE_CONFIRM_THRESHOLD
        if is_glm_embedding(provider_manager)
        else settings.RAG_DENSE_CONFIRM_THRESHOLD
    )

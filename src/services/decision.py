"""问答判定纯函数（从 QAService 抽出）。

这些判定决定「答了算不算成功」「要不要 @ 值班人」「置信度多少」，
是业务口径最集中、也最需要单独测试的地方。抽成纯函数后：

- 不依赖 QAService 实例状态（只依赖入参与配置/检索结果）；
- 可单独单测每条判据；
- 改口径时不必在 1300 行的服务类里翻找。

QAService 保留同名薄方法委托到这里，调用方（含既有单测）不受影响。
"""

from __future__ import annotations

import re

from src.config import settings
from src.domain.enums import QuestionCategory
from src.rag.pipeline import RAGResult

# LLM 拒答话术标记。提示词要求「知识库没有答案时」说这句，但状态仍是
# success，需要识别出来当作未命中处理（转 @ 值班人），避免问题沉底。
REFUSAL_MARKERS: tuple[str, ...] = (
    "这个问题我暂时没有资料",
    "暂时没有资料",
    "没有相关资料",
)

# 结构化拒答标记：提示词要求整条回答答不上来时在末尾追加，由模型显式判定，
# 不依赖话术长度或措辞。话术标记（REFUSAL_MARKERS）保留为兜底——旧提示词、
# 模型偶尔漏标记时仍能识别。
REFUSAL_FLAG = "[[NOKB]]"

# 拒答识别长度上限：拒答通常十几字；超过则多半是长答案里引用了这类字样。
REFUSAL_MAX_LEN = 60


class RefusalVerdict:
    """拒答判定结果。

    Attributes:
        is_refusal: 是否为拒答
        text: 去掉拒答标记后的答案文本（结构化标记必须从用户可见文本中剥离）
    """

    __slots__ = ("is_refusal", "text")

    def __init__(self, is_refusal: bool, text: str):
        self.is_refusal = is_refusal
        self.text = text


def safe_float(value) -> float:
    """
    把可能缺失/非数值的字段转成 float，异常时返回 0.0。

    测试常用 MagicMock 构造 KnowledgeItem，其属性会返回 Mock 而非数字，
    这里兜底避免比较时抛 TypeError。

    Args:
        value: 原始值

    Returns:
        可比较的浮点数
    """
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def is_refusal(text: str) -> bool:
    """
    判断 LLM 输出是否为「没有资料」式拒答。

    提示词要求知识库无答案时说「这个问题我暂时没有资料」，但这类回答
    状态仍是 SUCCESS，若不识别会漏掉 @ 值班人的接手。这里按标记词判定。

    两条判据（任一成立即拒答）：
    1. 整条回答较短且含标记词（历史上最常见的「一句话拒答」）；
    2. **首句**就是拒答话术——模型常接着说「知识库中未包含…请联系运营」
       把整条写到 60 字以上，只看总长度会漏判（真实链路实测）。
       首句长度同样有上限，避免长句里顺带提到标记词被误伤。

    Args:
        text: 已后处理的回答文本

    Returns:
        True 表示属于拒答
    """
    if not text:
        return False
    normalized = text.strip()
    if not any(marker in normalized for marker in REFUSAL_MARKERS):
        return False
    if len(normalized) <= REFUSAL_MAX_LEN:
        return True
    first = re.split(r"[。！？!?\n]", normalized, maxsplit=1)[0].strip()
    return len(first) <= REFUSAL_MAX_LEN and any(
        marker in first for marker in REFUSAL_MARKERS
    )


def strip_refusal_flag(text: str) -> tuple[str, bool]:
    """
    剥离结构化拒答标记，返回（可见文本, 是否带标记）。

    [[NOKB]] 是模型与后处理之间的控制信号，绝不能出现在用户看到的答案里。
    标记可能出现在任意位置（模型有时加在句末、有时跟换行），统一删除并把
    由此产生的尾部空行清掉。

    Args:
        text: 原始答案文本

    Returns:
        (剥离标记后的文本, 文本中是否出现过标记)
    """
    if not text or REFUSAL_FLAG not in text:
        return text or "", False
    cleaned = text.replace(REFUSAL_FLAG, "").strip()
    return cleaned, True


# 标记只在这条「全文」本身就是拒答时才算数：短句。
# 实测小模型会把标记加在「已经正常作答、只在末尾补了一句资料未覆盖」的
# 长答案后面（如「进某路径→填字段→提交，资料中未提到其他前置条件 [[NOKB]]」），
# 这种不是拒答，若按标记判 NO_MATCH 会把好答案沉底。
# 短答案不再要求命中固定话术：模型换个说法（「无法回答」）时，标记本身
# 就是它的显式判定信号。
_FLAGGED_REFUSAL_MAX_LEN = 80


def _flag_indicates_refusal(cleaned: str) -> bool:
    """带标记的文本是否确实是「没答上来」式拒答。"""
    return len(cleaned.strip()) <= _FLAGGED_REFUSAL_MAX_LEN


def verdict_refusal(text: str) -> RefusalVerdict:
    """
    综合结构化标记与话术做拒答判定。

    优先看模型显式标记（[[NOKB]]），话术启发式只作兜底：
    模型回「这个问题我暂时没有资料，但你可以去订单管理里看看……」时，
    纯话术 + 长度上限会漏判；有标记则不会。但标记本身也要过一道常识：
    只有「整条回答就是一句没资料」才算拒答，长答案末尾顺手带的标记不算。

    Args:
        text: 含标记的答案文本

    Returns:
        RefusalVerdict（is_refusal 与剥离标记后的可见文本）
    """
    cleaned, flagged = strip_refusal_flag(text)
    flagged_refusal = flagged and _flag_indicates_refusal(cleaned)
    return RefusalVerdict(is_refusal=flagged_refusal or is_refusal(cleaned), text=cleaned)


def is_low_relevance(
    rag_result: RAGResult,
    dense_confirm_threshold: float,
) -> bool:
    """
    判断检索结果是否「没有真正命中相关卡」。

    判据（任一成立则视为相关，全部不成立才算低相关）：
    - 首卡经规则重排确认（relevance > 0）
    - 首卡经语义确认（dense_similarity ≥ 语义确认阈值）
    - 首卡来自 Dense 召回且带了相似度（旧数据兼容）

    为什么不能只看规则分：规则只看 title / one_liner / anchors 的字面重合，
    用户口语换说法（「货到了没签字咋证明」对 POD 卡）时规则给 0 分，
    但语义召回其实已经排在第一位。只看规则会把召回正确的卡判成「没资料」。

    Args:
        rag_result: RAG 检索结果
        dense_confirm_threshold: 当前 embedding provider 下的语义确认阈值

    Returns:
        True 表示低相关，不应算成功
    """
    if not rag_result.documents or not rag_result.sources:
        return True

    top = rag_result.documents[0]

    source = getattr(top, "relevance_source", "")
    if source in ("rule", "dense", "rerank"):
        return False

    if float(getattr(top, "relevance", 0.0)) > 0.0:
        return False

    dense_sim = float(getattr(top, "dense_similarity", 0.0))
    if dense_sim > 0.0:
        return dense_sim < dense_confirm_threshold

    return True


def calculate_confidence(
    rag_result: RAGResult,
    category: QuestionCategory | None,
    dense_confirm_threshold: float,
) -> float:
    """
    根据检索确认强度计算回答置信度。

    只反映「检索是否真的确认了相关卡」：
    - 规则确认（字面锚点命中）= 0.85，最高置信
    - 语义确认：阈值处 0.6，线性升到 1.0 处 0.95
    - 精排确认：阈值处 0.7，趋近 1.0 时 0.95
    - 多张已确认卡相互佐证：每多一张 +0.03，最多 +0.10
    - 无任何确认信号：0.5

    Args:
        rag_result: RAG 检索结果
        category: 问题分类
        dense_confirm_threshold: 当前 embedding provider 下的语义确认阈值

    Returns:
        置信度值 (0.0-1.0)
    """
    docs = rag_result.documents
    if not docs:
        return 0.0

    top = docs[0]
    source = getattr(top, "relevance_source", "") or ""
    relevance = safe_float(getattr(top, "relevance", 0.0))
    dense_sim = safe_float(getattr(top, "dense_similarity", 0.0))

    if source == "rule" or (not source and relevance > 0.0):
        base = 0.85
    elif source == "rerank":
        rerank_score = safe_float(getattr(top, "rerank_score", 0.0))
        threshold = settings.RAG_RERANK_CONFIRM_THRESHOLD
        span = max(1.0 - threshold, 1e-6)
        ratio = min(max((rerank_score - threshold) / span, 0.0), 1.0)
        base = 0.7 + 0.25 * ratio
    elif source == "dense" or dense_sim > 0.0:
        threshold = dense_confirm_threshold
        span = max(1.0 - threshold, 1e-6)
        ratio = min(max((dense_sim - threshold) / span, 0.0), 1.0)
        base = 0.6 + 0.35 * ratio
    else:
        base = 0.5

    confirmed = 0
    for doc in docs:
        doc_source = getattr(doc, "relevance_source", "") or ""
        if doc_source in ("rule", "dense", "rerank"):
            confirmed += 1
    if confirmed > 1:
        base += min(0.03 * (confirmed - 1), 0.10)

    base = min(base, 0.95)

    if category == QuestionCategory.OPERATION_GUIDE:
        return min(base, 0.90)
    if category == QuestionCategory.ANOMALY_TROUBLESHOOT:
        return min(base, 0.85)
    return base

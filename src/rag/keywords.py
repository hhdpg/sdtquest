"""中文关键词提取（Sparse 通道的检索锚点）。

从 `HybridRetriever` 抽出的纯函数模块：不含状态、不依赖向量库，可单独
测试与复用（评估脚本、离线分析）。

中文没有天然词边界，这里用 n-gram 近似：先按标点切分，再对中文片段取
2~4 字滑动窗口，同时保留英文/数字连续串。

**为什么不能简单地「取前 N 个」**（2026-12-01 实测）：
原实现按生成顺序截断，长问句开头的噪声 n-gram 会占满配额，把关键术语
挤掉——
  「客户在微信点击这个链接显示：请求IP已拉入黑名单」
  只提取到 'IP' + 一串「客户在微/户在微信…」，'黑名单' 全丢。
因此改为「先按区分度排序再截断」：日期/修饰性 4-gram 排后，
术语（含 IP/字段名等英文、或与业务术语高度相关的片段）排前。
"""

from __future__ import annotations

import re

from src.config import settings

# 关键词检索的停用词：这些疑问/虚词几乎出现在任何问句中，
# 作为 OR 条件只会引入噪声，不能反映问题的具体主题。
SPARSE_STOPWORDS: tuple[str, ...] = (
    "如何", "怎么", "怎样", "什么", "哪里", "在哪", "哪个",
    "为什么", "是不是", "能不能", "可以", "请问", "一下",
    "操作", "使用", "需要", "应该", "我要", "我想", "帮我",
)

# 时间/程度修饰片段：出现在问句开头，对检索无区分度，排序时靠后。
TEMPORAL_FRAGMENTS: tuple[str, ...] = (
    "昨天", "今天", "前天", "刚才", "一直", "开始", "反馈", "辛苦", "帮忙",
)

# 业务术语高频片段：命中它们的中文 n-gram 更可能是真正的检索锚点。
DOMAIN_TERMS: tuple[str, ...] = (
    "小程序", "黑名单", "加载", "登录", "登不上", "运单", "月结", "账",
    "审批", "报表", "体积", "重量", "字段", "标签", "权限", "下单",
    "导出", "导入", "接口", "报错", "支付", "退款", "库存",
)

# 英文/数字连续串
_LATIN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]+|\d+")
# 中文片段
_CHINESE_RE = re.compile(r"[\u4e00-\u9fff]+")
# 判断含英文/数字
_LATIN_CHAR_RE = re.compile(r"[A-Za-z0-9_]")
_CHINESE_FULL_RE = re.compile(r"[\u4e00-\u9fff]+")


def is_meaningful_keyword(token: str) -> bool:
    """
    判断关键词是否有检索区分度。

    过滤掉过短片段和疑问/虚词 n-gram（如「如何」「何创」），
    这类词几乎出现在任何问句中，加入 OR 条件只会引入噪声。

    Args:
        token: 候选关键词

    Returns:
        是否保留该关键词
    """
    if len(token) < 2:
        return False

    # 纯英文/数字直接保留
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]+|\d+", token):
        return True

    # 关键词若由疑问/虚词构成则丢弃
    for stopword in SPARSE_STOPWORDS:
        if token in stopword or stopword in token:
            return False
    return True


def keyword_priority(token: str) -> tuple:
    """
    关键词区分度排序（越小越靠前，截断时优先保留）。

    排序依据：
    1. 含英文/数字的术语（IP、appId、字段名）最优先——它们是精确锚点；
    2. 命中业务术语词表的中文片段次之；
    3. 日期/时间类修饰片段靠后（「昨天开始」「一直加载」）

    **只在同一长度档内按类别排序**：长度更长的 n-gram 更具体，
    必须排在短片段前（「创建订单」优于「创建」），否则会被 2-gram
    占满配额。因此第一个排序键是「长度降序」，类别只用于同长度内比较。

    Args:
        token: 关键词

    Returns:
        排序键
    """
    has_latin = bool(_LATIN_CHAR_RE.search(token))
    is_temporal = any(t in token for t in TEMPORAL_FRAGMENTS)
    is_term = any(t in token for t in DOMAIN_TERMS)
    return (
        1 if is_temporal and not (has_latin or is_term) else 0,
        0 if (has_latin or is_term) else 1,
        -len(token),
    )


def fold_contained(keywords: list[str]) -> list[str]:
    """
    折叠纯包含关系的滑窗碎片（短词是长词的子串则丢弃）。

    中文 n-gram 会把「接口下单」同时产出「接口下单 / 接口下 / 接口 /
    下单」等互相包含的碎片。它们语义相同却各占一个配额，把后面的真实
    业务词（「密钥认证」在第 11 位）挤出窗口，导致 Sparse 通道漏召。
    折叠后「接口下单」只占 1 席，密钥认证就能进带。

    ⚠️ **只处理包含关系，不碰部分重叠**（2026-12-07 实测）：
    曾尝试用最长公共子串合并「始就有点/就有点问」这类移位碎片，结果把
    「批量下单/批量导入」这种共享前缀的不同业务词也合并了，真实集 Top-1
    从 78% 掉到 72%。移位碎片天然会被 keyword_priority 排在业务词之后、
    在截断时自然出局，不需要显式合并。

    Args:
        keywords: 已按区分度排序的关键词

    Returns:
        去包含冗余后的关键词（保持原区分度顺序）
    """
    kept: list[str] = []
    for kw in keywords:
        if any(kw != k and kw in k for k in kept):
            continue
        kept.append(kw)
    return kept


def tokenize(text: str) -> list[str]:
    """
    把文本切成检索 token（查询与文档共用，避免口径漂移）。

    规则与 Sparse 通道完全一致：英文/数字连续串整体保留；中文片段
    长度 ≤4 时整段作为一个 token，再叠加 4/3/2 字滑动窗口（长词更具体）。
    **不去重、不截断**：BM25 需要真实词频（tf），由调用方按需去重。

    Args:
        text: 任意文本

    Returns:
        token 列表（可能重复；按出现顺序，latin 在前）
    """
    tokens: list[str] = list(_LATIN_RE.findall(text or ""))
    for segment in _CHINESE_RE.findall(text or ""):
        seg_len = len(segment)
        if seg_len <= 4:
            tokens.append(segment)
        for size in (4, 3, 2):
            # 短片段已整段进入；窗口长度不短于片段时只会重复整段，
            # 重复会虚增 tf 与文档长度（BM25 失真），必须跳过。
            if seg_len <= size:
                continue
            for start in range(seg_len - size + 1):
                tokens.append(segment[start:start + size])
    return tokens


def extract_keywords(query: str, max_keywords: int | None = None) -> list[str]:
    """
    从查询中提取用于字面匹配的关键词。

    Args:
        query: 查询文本
        max_keywords: 最多保留个数，默认 RAG_SPARSE_MAX_KEYWORDS

    Returns:
        去重后的关键词列表（按区分度降序）
    """
    limit = max_keywords if max_keywords is not None else settings.RAG_SPARSE_MAX_KEYWORDS

    keywords: list[str] = []
    seen: set[str] = set()

    def _add(token: str) -> None:
        if not is_meaningful_keyword(token):
            return
        if token not in seen:
            seen.add(token)
            keywords.append(token)

    for token in tokenize(query):
        _add(token)

    # 按区分度重排后再截断，保证业务术语不被前缀噪声挤掉
    keywords.sort(key=keyword_priority)
    keywords = fold_contained(keywords)
    return keywords[:limit]


def count_exact_sparse_hits(query: str, items) -> int:
    """
    统计 Sparse 结果中「高区分度关键词」的命中数量（双路兜底用）。

    区分度定义：从问题里提取的关键词中，长度 >=3 且含英文/数字/下划线，
    或长度 >=4 的中文串（如完整报错片段、专有名词）。这类词 Dense 常因
    语义稀释给低分，但字面命中几乎不会误召回。纯泛词（2-3 字中文）不计。

    Args:
        query: 用户问题
        items: Sparse 命中的候选（KnowledgeItem 列表）

    Returns:
        同时满足「在候选中命中」的区分度关键词个数
    """
    if not items:
        return 0

    keywords = extract_keywords(query)
    distinctive = [
        k for k in keywords
        if (bool(_LATIN_CHAR_RE.search(k)) and len(k) >= 3)
        or (len(k) >= 4 and _CHINESE_FULL_RE.fullmatch(k))
    ]
    if not distinctive:
        return 0

    hit = 0
    for item in items:
        doc = f"{item.title} {item.content} {item.one_liner or ''}"
        if any(k in doc for k in distinctive):
            hit += 1
    return hit

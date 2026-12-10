"""检索融合与排序的纯函数。

从 `HybridRetriever` 抽出的无状态算法：RRF 融合、多视角按卡聚合、
向量首位保护。不含向量库/配置以外的依赖，可单独测试与离线评估。

这些函数是检索排序链路的核心，抽出来是为了：

- 单一职责，改一处不必读 1400 行的检索器；
- 可单独评测（固定候选池，比较纯函数前后差异）；
- 复用（评估脚本、离线分析可直接调用）。
"""

from __future__ import annotations

from collections import defaultdict

from loguru import logger

from src.config import settings
from src.domain.models import KnowledgeItem


def rrf_merge(
    rrf_k: int,
    *result_lists: list[KnowledgeItem],
) -> list[tuple[KnowledgeItem, float]]:
    """
    Reciprocal Rank Fusion 融合排序。

    算法: score = sum(1 / (k + rank_i))

    Args:
        rrf_k: RRF 的 k 参数（越大越平滑，默认 60）
        *result_lists: 多个检索结果列表

    Returns:
        (知识条目, RRF 分数) 列表，按分数降序
    """
    scores: dict[str, float] = defaultdict(float)
    items_map: dict[str, KnowledgeItem] = {}

    for results in result_lists:
        for rank, item in enumerate(results):
            scores[item.id] += 1.0 / (rrf_k + rank + 1)
            items_map[item.id] = item

    sorted_items = sorted(
        scores.items(),
        key=lambda x: x[1],
        reverse=True,
    )
    return [(items_map[doc_id], score) for doc_id, score in sorted_items]


def aggregate_dense_by_card(
    scored: list[tuple[KnowledgeItem, float]],
) -> list[tuple[KnowledgeItem, float]]:
    """
    把多视角 Dense 结果按 card_id 聚合。

    一张卡有 qa/summary/detail 多个视图向量，检索会分别命中。

    **排序以「该卡最高视图相似度」为主**——这是相关性最可靠的信号；
    多视图命中数只作同分 tiebreaker。不能按视图名次累加（RRF）：
    detail 块多的卡会靠「视图数量」刷分反超单视图更相关的卡
    （实测：企微卡 7 个 detail 块盖过相似度更高的 gold 标签卡）。

    同时把命中的 detail 块按块序号记到 item.detail_hits，供上层只
    回填命中的块而不是整篇 detail。

    Args:
        scored: (条目, 相似度) 列表，已按相似度降序；条目 id 已是 card_id

    Returns:
        按最高视图相似度降序的 (代表条目, 最高视图相似度) 列表
    """
    best: dict[str, tuple[KnowledgeItem, float]] = {}
    view_hits: dict[str, int] = defaultdict(int)
    hits: dict[str, dict[int, str]] = {}

    for item, sim in scored:
        cid = item.id
        view_hits[cid] += 1
        if item.view == "detail" and item.content:
            hits.setdefault(cid, {})[item.chunk_index] = item.content
        prev = best.get(cid)
        if prev is None or sim > prev[1]:
            best[cid] = (item, sim)

    ordered = sorted(
        best.items(),
        key=lambda kv: (kv[1][1], view_hits[kv[0]]),
        reverse=True,
    )

    ranked: list[tuple[KnowledgeItem, float]] = []
    for cid, (item, sim) in ordered:
        chunk_map = hits.get(cid)
        if chunk_map:
            seen: set[str] = set()
            blocks = []
            for idx in sorted(chunk_map):
                text = chunk_map[idx]
                if text not in seen:
                    seen.add(text)
                    blocks.append(text)
            item.detail_hits = blocks
        ranked.append((item, sim))

    return ranked


def protect_top_dense_hit(
    reranked: list[KnowledgeItem],
    dense_scored: list[tuple[KnowledgeItem, float]],
    dense_sim_by_id: dict[str, float],
) -> list[KnowledgeItem]:
    """
    规则重排若把「向量首位」压得太靠后，把它提回第 1。

    触发条件（同时满足才提）：
    - 向量首位仍在重排结果里（没被挤出候选池）
    - 它被规则排到第 2 名之后
    - **它自身已通过规则确认（relevance > 0）**
    - 它的 Dense 相似度明显高于当前首卡（差值 ≥ 保护阈值），
      说明语义上它是更可靠的答案，规则压低属于字面偏好误伤

    第 3 条是 2026-12-08 补的：此前只比 dense 差值，会把「规则分 0、仅靠
    0.03 的 dense 微弱优势」的泛词相似卡硬提第 1，反而压掉规则已确认的
    正确卡（实测「新建运单需要配置些什么」「顺店通 这个标签怎么用」两题
    因此丢分）。保护只应在「两种信号都认为相关、只是排序有分歧」时生效。

    不触发时原样返回，不干扰规则判断。

    Args:
        reranked: 规则重排后的候选
        dense_scored: 带 Dense 分数的原始排序
        dense_sim_by_id: card_id → Dense 相似度

    Returns:
        可能调整过首位的候选列表
    """
    if len(reranked) < 2 or not dense_scored:
        return reranked

    top_dense_id = dense_scored[0][0].id
    top_dense_sim = float(dense_sim_by_id.get(top_dense_id, 0.0))
    if top_dense_sim <= 0:
        return reranked

    pos = next(
        (i for i, it in enumerate(reranked) if it.id == top_dense_id), None
    )
    if pos is None or pos == 0:
        return reranked

    if reranked[pos].relevance <= 0:
        return reranked

    current_top_sim = float(dense_sim_by_id.get(reranked[0].id, 0.0))
    margin = settings.RAG_DENSE_PROTECT_MARGIN
    if top_dense_sim - current_top_sim < margin:
        return reranked
    protected = [reranked[pos]] + [it for it in reranked if it.id != top_dense_id]
    logger.info(
        "重排压制保护：向量首位提回第 1 | card={} | dense@{:.3f} vs 首卡 {:.3f} | 原位置={}",
        top_dense_id, top_dense_sim, current_top_sim, pos + 1,
    )
    return protected

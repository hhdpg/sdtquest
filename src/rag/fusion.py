"""检索融合与排序的纯函数。

从 `HybridRetriever` 抽出的无状态算法：RRF 融合、多视角按卡聚合。
（原「向量首位保护」已并入统一排序 `src/rag/ranking.py`。）
不含向量库以外的依赖，可单独测试与离线评估。

这些函数是检索排序链路的核心，抽出来是为了：

- 单一职责，改一处不必读 1400 行的检索器；
- 可单独评测（固定候选池，比较纯函数前后差异）；
- 复用（评估脚本、离线分析可直接调用）。
"""

from __future__ import annotations

from collections import defaultdict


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

"""检索分阶段 trace。

记录一次检索在每一阶段（Dense / Sparse / RRF / 规则重排 / 进 Prompt）的
候选与分数，用于回答「正确的卡是在哪一步被丢掉的」。

设计约束:
    · 只记 card_id 与分数，不记正文——一张卡的正文可能有 600 字，
      全量落库会让 question_records 表迅速膨胀。
    · 每阶段最多保留 TOP_N，足够定位问题又控制体积。
    · 失败不可影响主链路：trace 构造异常必须被吞掉。

典型用法:
    >>> trace = RetrievalTrace(query="怎么开单")
    >>> trace.dense = [(item.id, 0.53), ...]
    >>> record["retrieval_trace"] = trace.to_dict()
"""

from dataclasses import dataclass, field

# 每阶段保留的候选数上限：够定位「第几名被丢」，又不至于把表撑爆
TOP_N = 20


@dataclass
class RetrievalTrace:
    """一次检索的分阶段记录。"""

    query: str = ""
    # 实际用于检索的查询（追问改写后可能与 query 不同）
    search_query: str = ""
    category: str = ""
    # 融合前 Dense 带分数的候选（已过阈值）
    dense: list[tuple[str, float]] = field(default_factory=list)
    # Sparse 命中的候选（无分数，字面匹配）
    sparse: list[str] = field(default_factory=list)
    # RRF 融合后顺序
    rrf: list[str] = field(default_factory=list)
    # 规则重排后：[card_id, rule_score, dense_sim]
    rerank: list[tuple[str, float, float]] = field(default_factory=list)
    # 精排 shadow 结果（reranker 只算不生效）：[card_id, reranker_score]
    # 与 rerank 并列落库，便于事后对比「规则 vs reranker」逐条差异。
    rerank_shadow: list[tuple[str, float]] = field(default_factory=list)
    rerank_shadow_backend: str = ""
    # 最终进入 Prompt 的卡
    prompt_cards: list[str] = field(default_factory=list)
    prompt_truncated: bool = False
    # Dense 通道故障、靠 Sparse 兜底作答时为 True（诊断用：这类回答召回面变窄）。
    # 注意与 qa_service 写入的 "degraded" 区分：那个指「LLM 生成失败降级返回原文」，
    # 这里特指「检索召回降级」，用不同的键避免在同一份 trace 里互相覆盖。
    retrieval_degraded: bool = False
    # 判定的相关性确认来源（首卡）
    relevance_source: str = ""
    status: str = ""
    no_match_reason: str = ""
    # P2-1 文档 chunk 兜底命中：[[chunk_id, dense_sim], ...]（默认关，为空）
    chunk_fallback: list[tuple[str, float]] = field(default_factory=list)

    def to_dict(self) -> dict:
        """转为可 JSON 序列化的 dict。"""
        return {
            "query": self.query,
            "search_query": self.search_query,
            "category": self.category,
            "dense": [[cid, round(sim, 4)] for cid, sim in self.dense[:TOP_N]],
            "sparse": self.sparse[:TOP_N],
            "rrf": self.rrf[:TOP_N],
            "rerank": [
                [cid, round(rule, 3), round(sim, 4)]
                for cid, rule, sim in self.rerank[:TOP_N]
            ],
            "rerank_shadow": [
                [cid, round(score, 4)] for cid, score in self.rerank_shadow[:TOP_N]
            ],
            "rerank_shadow_backend": self.rerank_shadow_backend,
            "prompt_cards": self.prompt_cards[:TOP_N],
            "prompt_truncated": self.prompt_truncated,
            "retrieval_degraded": self.retrieval_degraded,
            "relevance_source": self.relevance_source,
            "status": self.status,
            "no_match_reason": self.no_match_reason,
            "chunk_fallback": [
                [cid, round(sim, 4)] for cid, sim in self.chunk_fallback[:TOP_N]
            ],
        }

    def rank_of(self, card_id: str) -> dict[str, int]:
        """
        某张卡在各阶段的名次（1 起），未出现为 0。

        诊断时最常用的查询：「gold 卡在 dense 第 3、rrf 第 5、rerank 后掉了」。

        Args:
            card_id: 卡片 ID

        Returns:
            {"dense": n, "sparse": n, "rrf": n, "rerank": n, "prompt": n}
        """
        result: dict[str, int] = {}
        if card_id in [c for c, _ in self.dense]:
            result["dense"] = [c for c, _ in self.dense].index(card_id) + 1
        if card_id in self.sparse:
            result["sparse"] = self.sparse.index(card_id) + 1
        if card_id in self.rrf:
            result["rrf"] = self.rrf.index(card_id) + 1
        if card_id in [c for c, _, _ in self.rerank]:
            result["rerank"] = [c for c, _, _ in self.rerank].index(card_id) + 1
        if card_id in self.prompt_cards:
            result["prompt"] = self.prompt_cards.index(card_id) + 1
        return result

"""规则重排后端：包装九条规则（`CardScorer`），行为与现状逐位一致。

阶段 0 的职责：
    让「规则」也走统一的 `Reranker` 契约。这样 shadow 对比时，
    规则与 cross-encoder 在同一接口下产出，比较口径一致。

为什么单独成类而不是直接删检索器里的代码：
    上线遵循「先契约化、后替换」。检索器在 `RERANKER_MODE=off` 时
    仍走原有 `_rerank_with_rules` 路径（零改动），本类用于影子对比与
    后续正式切换；两者内部算法是同一份 `CardScorer`，不会漂移。
"""

from __future__ import annotations

from typing import Callable, Sequence

from loguru import logger

from src.config import settings
from src.rag.card_scoring import CardScorer
from src.rag.rerank.base import RerankCandidate, RerankResult, Reranker


class RuleReranker(Reranker):
    """基于九条关键词规则的精排器。

    Attributes:
        name: 固定 "rule"
        corpus_provider: 返回全库卡片 dict 的可选回调。IDF 基于全库
            计算才稳定（与检索器一致）；为 None 时退化为用候选集拟合。
    """

    name = "rule"

    def __init__(self, corpus_provider: Callable[[], list[dict]] | None = None):
        """
        初始化。

        Args:
            corpus_provider: 全库卡片提供者（用于 IDF 拟合）
        """
        self._scorer: CardScorer | None = None
        self._corpus_provider = corpus_provider

    def _get_scorer(self) -> CardScorer:
        """惰性初始化打分器（与检索器同一份配置来源）。"""
        if self._scorer is None:
            self._scorer = CardScorer.from_config()
        return self._scorer

    async def rerank(
        self,
        query: str,
        candidates: Sequence[RerankCandidate],
        top_n: int,
    ) -> RerankResult:
        """
        用规则对候选打分排序。

        与检索器 `_rerank_with_rules` 同算法：按全库 IDF 打分、过滤阈值、
        同分按 title 包含决胜，并在末尾做「向量首位提回」保护，保证与
        线上规则排序逐位一致。

        Args:
            query: 用户问题
            candidates: 待排序候选
            top_n: 返回条数

        Returns:
            RerankResult（backend="rule"）
        """
        if not candidates:
            return RerankResult(ranked=[], backend=self.name, mode="off",
                                threshold_hit=False)

        # 与线上一致：打分优先用**全库原始卡片**。向量库往返 / KnowledgeItem
        # 适配会丢失 one_liner 等字段，直接拿适配 dict 打分会让分数失真、
        # 排序漂移。按 card_id 回查 corpus，查不到才回退候选自带 dict。
        corpus = self._corpus_provider() if self._corpus_provider else None
        by_cid = {c.get("card_id"): c for c in corpus} if corpus else {}
        card_dicts = [by_cid.get(c.card_id) or c.card for c in candidates]
        fit_cards = corpus if corpus else card_dicts

        scorer = self._get_scorer().fit(fit_cards)
        ranked = scorer.rank(query, card_dicts, top_k=len(card_dicts))

        if not ranked:
            # 规则分全部低于阈值：等价于「无命中，信任向量排序」
            served = [(c.card_id, 0.0) for c in candidates[:top_n]]
            return RerankResult(ranked=served, backend=self.name, mode="off",
                                threshold_hit=False)

        ranked_ids = [(d["card_id"], float(s)) for s, d in ranked]
        # 补齐规则未覆盖的候选（保持原相对顺序，分数 0）
        seen = {cid for cid, _ in ranked_ids}
        for c in candidates:
            if c.card_id not in seen:
                ranked_ids.append((c.card_id, 0.0))

        # 重排压制保护：规则把向量首位错误压低时提回第 1（与检索器一致）
        ranked_ids = self._protect_top_dense(query, ranked_ids, candidates)

        return RerankResult(ranked=ranked_ids[:top_n], backend=self.name, mode="off")

    def _protect_top_dense(
        self,
        query: str,
        ranked: list[tuple[str, float]],
        candidates: Sequence[RerankCandidate],
    ) -> list[tuple[str, float]]:
        """
        向量首位若被规则压到第 2 名之后、自身已过规则阈值且语义明显更优，则提回第 1。

        与 `HybridRetriever._protect_top_dense_hit` 判定一致：只允许「规则已确认
        （score > 0）」的向量首位提回，避免用未确认的泛词语义否决规则证据。

        Args:
            query: 用户问题（仅日志）
            ranked: 规则排序结果
            candidates: 原始候选（按其顺序即 Dense 聚合顺序）

        Returns:
            可能调整过首位的排序
        """
        if len(ranked) < 2 or not candidates:
            return ranked

        sim_by_id = {c.card_id: float(c.dense_similarity) for c in candidates}
        # 「向量首位」= 候选中 Dense 相似度最高者（与检索器 dense_scored[0]
        # 同口径；候选池由 RRF 顺序传入，不能拿 candidates[0] 当向量首位）。
        top_dense = max(candidates, key=lambda c: c.dense_similarity)
        top_dense_id = top_dense.card_id
        top_dense_sim = sim_by_id.get(top_dense_id, 0.0)
        if top_dense_sim <= 0:
            return ranked

        pos = next((i for i, (cid, _) in enumerate(ranked) if cid == top_dense_id), None)
        if pos is None or pos == 0:
            return ranked

        # 与检索器一致：只有规则已确认（score > 0）的向量首位才允许提回
        if ranked[pos][1] <= 0:
            return ranked

        current_top_sim = sim_by_id.get(ranked[0][0], 0.0)
        if top_dense_sim - current_top_sim < settings.RAG_DENSE_PROTECT_MARGIN:
            return ranked
        logger.debug(
            "规则精排·向量首位提回 | card={} | dense@{:.3f} vs 首卡 {:.3f} | 原位置={}",
            top_dense_id, top_dense_sim, current_top_sim, pos + 1,
        )
        return [ranked[pos]] + [x for x in ranked if x[0] != top_dense_id]

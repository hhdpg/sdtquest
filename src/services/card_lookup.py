"""补卡查重：在补新卡前先看已有卡池里有没有「像同一件事」的卡。

为什么需要
----------
每问必补一张新卡会导致同质卡膨胀：Dense 检索时这些高度相似的卡互相
挤占 top-k，真正该答的那张反而被淹，用户拿到「符合度不高」的卡。
市面成熟做法是「入库前先查重：能并入老卡就并入，别新建」。
本模块提供查重能力，供看板表单与草稿生成共用。

打分口径
--------
复用正式检索同源的 CardScorer（同一套字段权重/IDF/域隔离规则），
保证「查重认为像」与「检索时会不会抢位」是同一标准，不做第二套近似。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from loguru import logger

# 相似度达到此分即「高度疑似同一件事」，应优先并入老卡而非新建。
# 与 CardScorer 的 keyword_score 阈值同量纲；候选池里分最高者超此线即判重。
MERGE_SCORE = 8.0
# 返回给人工参考的相似卡上限
TOP_SIMILAR = 3


class CardLookup:
    """基于全库卡池的相似卡查找（懒加载 + 签名缓存）。"""

    def __init__(self, cards_dir: str | Path = "data/cards"):
        """
        Args:
            cards_dir: 卡片根目录
        """
        self.cards_dir = Path(cards_dir)
        self._scorer: Any = None
        self._cards: list[dict] = []
        self._sig: tuple = ()
        self._tried = False

    def _ensure(self) -> bool:
        """懒加载打分器；卡片目录变更（mtime+数量）时重新加载。"""
        if not self.cards_dir.is_dir():
            return False
        sig = self._signature()
        if self._tried and self._scorer is not None and sig == self._sig:
            return True
        self._tried = True
        try:
            from src.rag.card_loader import load_cards
            from src.rag.card_scoring import CardScorer

            cards = load_cards(self.cards_dir)
            if not cards:
                return False
            self._cards = cards
            self._scorer = CardScorer.from_config().fit(cards)
            self._sig = sig
            return True
        except Exception as e:
            logger.warning("查重打分器初始化失败 | error={}", e)
            return False

    def _signature(self) -> tuple:
        """卡片目录变更签名（数量 + 最大 mtime），用于缓存失效。"""
        count, max_mtime = 0, 0.0
        try:
            for p in self.cards_dir.rglob("*.yaml"):
                try:
                    st = p.stat()
                except OSError:
                    continue
                count += 1
                max_mtime = max(max_mtime, st.st_mtime)
        except OSError:
            pass
        return (count, max_mtime)

    def find(self, question: str, top_k: int = TOP_SIMILAR) -> list[dict]:
        """
        查找与问题最相似的已有卡。

        Args:
            question: 用户问题 / 待补卡标题
            top_k: 返回条数（默认最多 3 张）

        Returns:
            [{card_id, title, score, module, merge_suggested}]，按分数降序；
            无相似卡或打分器不可用时返回空列表
        """
        q = (question or "").strip()
        if len(q) < 2 or not self._ensure():
            return []
        scorer = self._scorer
        if scorer is None:
            return []
        try:
            # 取比 top_k 更宽的候选再截断，避免阈值把有效卡滤掉后不够数
            ranked = scorer.rank(q, self._cards, top_k=max(top_k, 3))
        except Exception as e:
            logger.debug("查重打分失败 | error={}", e)
            return []

        out: list[dict] = []
        for score, card in ranked[:top_k]:
            out.append({
                "card_id": str(card.get("card_id") or ""),
                "title": str(card.get("title") or ""),
                "module": str(card.get("module") or ""),
                # 完整答案与问法：审核人员要据此判断「老卡能不能答这个问题」，
                # 只看标题没法判断答案是否一致/够不够。
                "one_liner": str(card.get("one_liner") or ""),
                "body": str(card.get("body") or card.get("detail") or ""),
                "anchors": [str(a) for a in (card.get("anchors") or [])],
                "question_patterns": [str(p) for p in (card.get("question_patterns") or [])],
                "score": round(float(score), 2),
                "merge_suggested": float(score) >= MERGE_SCORE,
            })
        return out

    def best(self, question: str) -> dict | None:
        """返回最相似的一张卡（含分数），供草稿生成判 new/amend。"""
        found = self.find(question, top_k=1)
        return found[0] if found else None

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
        """懒加载卡池；卡片目录变更（mtime+数量）时重新加载。"""
        if not self.cards_dir.is_dir():
            return False
        sig = self._signature()
        if self._tried and sig == self._sig:
            return bool(self._cards)
        self._tried = True
        try:
            from src.rag.card_loader import load_cards

            self._cards = load_cards(self.cards_dir)
            # 打分器按需再建（仅 find() 需要，get_by_id() 不该为它付成本）
            self._scorer = None
            self._sig = sig
            return bool(self._cards)
        except Exception as e:
            logger.warning("卡片池初始化失败 | error={}", e)
            return False

    def _ensure_scorer(self) -> bool:
        """按需构建打分器（复用已加载卡池）。"""
        if not self._ensure():
            return False
        if self._scorer is not None:
            return True
        try:
            from src.rag.card_scoring import CardScorer

            self._scorer = CardScorer.from_config().fit(self._cards)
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
        if len(q) < 2 or not self._ensure_scorer():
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
                **self._public_card(card),
                "score": round(float(score), 2),
                "merge_suggested": float(score) >= MERGE_SCORE,
            })
        return out

    def get_by_id(self, card_id: str) -> dict | None:
        """
        按 card_id 取整张老卡（审核页要据此判断「能不能并入」）。

        与 find() 共用同一份懒加载卡池；card_id 与文件名不一定相同，
        因此走内存索引而不是拼文件路径。

        Args:
            card_id: 目标卡 ID

        Returns:
            卡片 dict（含 card_id/title/one_liner/body/anchors/
            question_patterns/module/source_ref/owner/expires_at），
            找不到或卡池不可用返回 None
        """
        cid = (card_id or "").strip()
        if not cid or not self._ensure():
            return None
        for card in self._cards:
            if str(card.get("card_id") or "") == cid:
                return self._public_card(card)
        return None

    @staticmethod
    def _public_card(card: dict) -> dict:
        """把原始卡 dict 收敛成审核页要看的字段（不外泄内部字段）。"""
        return {
            "card_id": str(card.get("card_id") or ""),
            "title": str(card.get("title") or ""),
            "type": str(card.get("type") or ""),
            "module": str(card.get("module") or ""),
            # 完整答案与问法：审核人员要据此判断「老卡能不能答这个问题」，
            # 只看标题没法判断答案是否一致/够不够。
            "one_liner": str(card.get("one_liner") or ""),
            "body": str(card.get("body") or card.get("detail") or ""),
            "anchors": [str(a) for a in (card.get("anchors") or [])],
            "question_patterns": [str(p) for p in (card.get("question_patterns") or [])],
            "source_ref": [str(s) for s in (card.get("source_ref") or [])],
            "owner": str(card.get("owner") or ""),
            "verified_at": str(card.get("verified_at") or ""),
            "expires_at": str(card.get("expires_at") or ""),
        }

    def best(self, question: str) -> dict | None:
        """返回最相似的一张卡（含分数），供草稿生成判 new/amend。"""
        found = self.find(question, top_k=1)
        return found[0] if found else None

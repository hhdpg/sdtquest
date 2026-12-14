"""内存 BM25 稀疏检索索引。

为什么替换 Chroma 的 `where_document $contains`：
    旧实现每次检索都要按 `max(top_k*20, 200)` 放大做全库文档过滤，再由
    本地按关键词覆盖数排序。246 卡时无感，卡量上千后单次查询线性变慢，
    且把所有命中视图整批读回内存。

本实现把「卡」作为 BM25 文档（不是视图），在进程内建一次倒排，查询时只
打分 Top-N。语料变化由检索器的 `_corpus_signature` 感知并重建（246 卡
构建 <10ms）。字段权重用词频放大表达（title/one_liner ×3、anchors ×2、
body/detail ×1），BM25 的 tf 饱和会自然抑制高频词。

公式（Okapi BM25）：
    idf(t) = ln((N - df + 0.5) / (df + 0.5) + 1)
    score(d) = Σ idf(t) · tf·(k1+1) / (tf + k1·(1 - b + b·|d|/avgdl))
"""

from __future__ import annotations

import math
from collections import Counter
from typing import Any, Iterable

# 默认参数：k1 控制 tf 饱和速度，b 控制长度归一强度（BM25 常用取值）
DEFAULT_K1 = 1.5
DEFAULT_B = 0.75

# 字段权重：通过重复 token 的次数放大，避免为字段单独实现一套加权公式。
# question_patterns / error_signatures 必须参与：旧 $contains 扫描的是视图
# 文本（qa 视图 = title+anchors+问法+报错串），漏掉它们会让口语问法、
# 报错片段的字面召回退化。
DEFAULT_FIELD_WEIGHTS: dict[str, float] = {
    "title": 3.0,
    "one_liner": 3.0,
    "anchors": 2.0,
    "question_patterns": 2.0,
    "error_signatures": 2.0,
    "body": 1.0,
    "detail": 1.0,
}


def _card_tokens(card: dict, tokenize, field_weights: dict[str, float]) -> list[str]:
    """把一张卡拼成一个 token 多重集（字段权重以重复次数表达）。"""
    tokens: list[str] = []
    for field, weight in field_weights.items():
        value = card.get(field)
        if not value:
            continue
        if isinstance(value, (list, tuple)):
            text = " ".join(str(v) for v in value)
        else:
            text = str(value)
        reps = max(1, int(round(weight)))
        tokens.extend(tokenize(text) * reps)
    return tokens


class BM25Index:
    """一张卡一篇文档的 BM25 倒排索引。

    Attributes:
        n_docs: 文档（卡）数
        avgdl: 平均文档长度
    """

    def __init__(
        self,
        cards: Iterable[dict],
        tokenize,
        k1: float = DEFAULT_K1,
        b: float = DEFAULT_B,
        field_weights: dict[str, float] | None = None,
    ):
        """
        从全库卡片构建索引。

        Args:
            cards: 卡片 dict 列表（含 card_id/title/one_liner/anchors/body/detail）
            tokenize: 文本 → token 列表的分词函数（查询与文档共用）
            k1: BM25 的 k1 参数
            b: BM25 的 b 参数
            field_weights: 字段权重（缺省 DEFAULT_FIELD_WEIGHTS）
        """
        self.k1 = float(k1)
        self.b = float(b)
        weights = field_weights or DEFAULT_FIELD_WEIGHTS

        self._card_ids: list[str] = []
        self._meta: dict[str, dict] = {}
        self._doc_len: dict[str, int] = {}
        # 倒排表：token → [(card_id, tf)]。查询只遍历命中 token 的 posting，
        # 不扫全库——这是相对旧「全库 $contains 扫描」的核心收益。
        self._postings: dict[str, list[tuple[str, int]]] = {}
        self._df: Counter[str] = Counter()

        for card in cards:
            cid = card.get("card_id")
            if not cid:
                continue
            toks = _card_tokens(card, tokenize, weights)
            if not toks:
                continue
            tf = Counter(toks)
            self._card_ids.append(cid)
            self._meta[cid] = card
            self._doc_len[cid] = len(toks)
            for token, count in tf.items():
                self._postings.setdefault(token, []).append((cid, count))
                self._df[token] += 1

        self.n_docs = len(self._card_ids)
        total = sum(self._doc_len.values())
        self.avgdl = (total / self.n_docs) if self.n_docs else 0.0

    def _idf(self, token: str) -> float:
        df = self._df.get(token, 0)
        if df <= 0:
            return 0.0
        return math.log((self.n_docs - df + 0.5) / (df + 0.5) + 1.0)

    def score(self, query_tokens: Iterable[str]) -> list[tuple[str, float]]:
        """
        对全部文档打分并降序返回（只含有命中的文档）。

        Args:
            query_tokens: 查询 token 列表（可重复，按 tf 计）

        Returns:
            [(card_id, score), ...] 按 score 降序；全未命中返回空
        """
        q_tf = Counter(t for t in query_tokens if t)
        if not q_tf or not self.n_docs:
            return []

        scores: dict[str, float] = {}
        avgdl = self.avgdl or 1.0
        for token, q_count in q_tf.items():
            idf = self._idf(token)
            if idf <= 0:
                continue
            for cid, tf in self._postings.get(token, ()):
                norm = 1.0 - self.b + self.b * (self._doc_len[cid] / avgdl)
                score = idf * (tf * (self.k1 + 1.0)) / (tf + self.k1 * norm)
                scores[cid] = scores.get(cid, 0.0) + score * q_count

        ranked = [(cid, s) for cid, s in scores.items() if s > 0]
        ranked.sort(key=lambda x: x[1], reverse=True)
        return ranked

    def search(
        self,
        query_tokens: Iterable[str],
        top_k: int = 5,
        filters: dict[str, Any] | None = None,
    ) -> list[tuple[str, dict]]:
        """
        检索并返回 [(card_id, card_dict), ...]。

        Args:
            query_tokens: 查询 token
            top_k: 返回上限
            filters: 元数据过滤（标量→等值、列表/$in→in、$eq→等值）

        Returns:
            命中的卡片 dict（不含分数），按 BM25 分降序
        """
        matched = self.score(query_tokens)
        if filters:
            matched = [(cid, s) for cid, s in matched if _match(self._meta[cid], filters)]
        return [(cid, self._meta[cid]) for cid, _ in matched[:top_k]]


def _match(card: dict, filters: dict[str, Any]) -> bool:
    """最小元数据过滤：与 Chroma where 的标量/列表语义保持一致。"""
    for key, expected in filters.items():
        actual = card.get(key)
        if isinstance(expected, dict):
            if "$eq" in expected and actual != expected["$eq"]:
                return False
            if "$in" in expected and actual not in expected["$in"]:
                return False
        elif isinstance(expected, (list, tuple, set)):
            if actual not in expected:
                return False
        elif actual != expected:
            return False
    return True

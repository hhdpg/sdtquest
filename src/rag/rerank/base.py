"""精排契约：所有 reranker 实现共同遵守的接口与数据形状。

为什么要先定契约：
    「随时替换」的前提是调用方只认这层接口。规则、本地 ONNX、
    远程 TEI 三种实现只要满足 `Reranker.rerank`，替换时改配置即可，
    检索主流程与测试都不用动。

数据都以 `card_id` 作为唯一标识交换，避免跨实现传递富对象。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, Sequence, runtime_checkable


@dataclass(frozen=True)
class RerankCandidate:
    """送进精排的一张候选卡。

    Attributes:
        card_id: 卡片唯一标识
        card: 原始卡片 dict（title/one_liner/anchors/body/module/type），
            规则与 cross-encoder 都从这里取文本，避免二次回查磁盘
        dense_similarity: 召回阶段该卡的 Dense 相似度（可为 0）
    """

    card_id: str
    card: dict
    dense_similarity: float = 0.0


@dataclass
class RerankResult:
    """精排结果。

    Attributes:
        ranked: [(card_id, score), ...]，按 score 降序
        backend: 实际使用的后端（rule / onnx / http）
        mode: off / shadow / on
        fallback: 是否因异常回退（True 表示结果为规则兜底）
        threshold_hit: 是否有候选通过相关性阈值（False 时 ranked 为原始顺序，
            语义等同「规则无命中，信任向量排序」）
        error: 回退原因，便于日志与指标
    """

    ranked: list[tuple[str, float]] = field(default_factory=list)
    backend: str = "rule"
    mode: str = "off"
    fallback: bool = False
    threshold_hit: bool = True
    error: str = ""

    def ids(self) -> list[str]:
        """只取排序后的 card_id。"""
        return [cid for cid, _ in self.ranked]

    def score_by_id(self) -> dict[str, float]:
        """card_id → 精排分。"""
        return dict(self.ranked)


@runtime_checkable
class Reranker(Protocol):
    """精排器契约（结构化子类型，实现类无需显式继承）。"""

    name: str

    async def rerank(
        self,
        query: str,
        candidates: Sequence[RerankCandidate],
        top_n: int,
    ) -> RerankResult:
        """
        对候选重新排序。

        Args:
            query: 用户问题（已做追问改写）
            candidates: 召回并融合后的候选
            top_n: 返回条数上限

        Returns:
            RerankResult；实现内部异常应自行捕获并回退，不得向上抛
        """
        ...


class RerankerUnavailable(RuntimeError):
    """后端未就绪（模型缺失 / 服务未配置）时抛出，调用方据此回退规则。"""

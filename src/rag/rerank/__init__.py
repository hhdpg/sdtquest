"""检索精排（rerank）可插拔层。

定位：
    RRF 融合后的候选在这里重新排序，决定哪张卡送进 Prompt。当前线上
    由九条关键词规则（`CardScorer`）承担；未来可平滑替换为 cross-encoder
    （本地 ONNX / 生产 TEI 服务），调用方只依赖 `Reranker` 契约。

三种模式（`Settings.RERANKER_MODE`）：
    off    —— 只用规则重排（默认，等价于本模块引入前的行为）
    shadow —— 规则生效，reranker 并行算分只记录、不改变排序（零影响）
    on     —— reranker 生效排序，异常/超时自动回退规则

三种后端（`Settings.RERANKER_BACKEND`）：
    rule  —— RuleReranker（包 CardScorer，阶段 0 唯一实现）
    onnx  —— 本地 ONNX cross-encoder（阶段 1）
    http  —— 远程 TEI /rerank 服务（阶段 2）
"""

from src.rag.rerank.base import RerankCandidate, RerankResult, Reranker
from src.rag.rerank.rule import RuleReranker
from src.rag.rerank.factory import create_reranker

__all__ = [
    "Reranker",
    "RerankCandidate",
    "RerankResult",
    "RuleReranker",
    "create_reranker",
]

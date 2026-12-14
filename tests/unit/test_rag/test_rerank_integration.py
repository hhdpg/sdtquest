"""统一排序接入主链路测试（#11）。

替代原 shadow/on 精排接入测试：
    · off / 后端 rule：不用 CE 特征，排序仍可用（rule+dense+rrf）
    · 精排可用：CE 分作为特征参与总分
    · 精排失败/缺失：CE 特征缺席，不拉低总分、不丢卡
    · legacy 模式：回退按规则分排序
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from src.domain.models import KnowledgeItem
from src.rag.rerank.base import RerankResult
from src.rag.retriever import HybridRetriever

PA = pytest.mark.asyncio


def _items() -> list[KnowledgeItem]:
    return [
        KnowledgeItem(id="a", type="manual", title="A卡", content="正文A"),
        KnowledgeItem(id="b", type="manual", title="B卡", content="正文B"),
        KnowledgeItem(id="c", type="manual", title="C卡", content="正文C"),
    ]


@pytest.fixture
def retriever(monkeypatch):
    r = HybridRetriever(vectorstore=MagicMock(), embedding=MagicMock())
    monkeypatch.setattr(r, "_load_corpus", lambda: [])
    monkeypatch.setattr(
        r, "_scoring_dicts",
        lambda cands: [{"card_id": it.id, "title": it.title} for it in cands],
    )
    # 默认规则分 a>b>c
    monkeypatch.setattr(r, "_rule_scores", lambda q, cards: {"a": 8.0, "b": 4.0, "c": 1.0})
    return r


def _rrf() -> dict[str, float]:
    return {"a": 0.03, "b": 0.02, "c": 0.01}


@PA
async def test_ce_absent_uses_rule_and_dense(retriever, monkeypatch):
    """精排关闭时 CE 特征缺席，排序由规则+dense+rrf 决定。"""
    from src.config import settings

    monkeypatch.setattr(settings, "RERANKER_MODE", "off")
    dense = {"a": 0.70, "b": 0.30, "c": 0.10}
    out = await retriever._rank_candidates("q", _items(), dense, _rrf(), 3)
    assert [it.id for it in out] == ["a", "b", "c"]
    # relevance 保留原始规则分
    assert out[0].relevance == 8.0
    assert out[0].rerank_score == 0.0


@PA
async def test_ce_feature_lifts_semantic_card(retriever, monkeypatch):
    """规则分低的卡若 CE 分高，可在总分上反超（不再靠手写保底分支）。"""
    from src.config import settings

    monkeypatch.setattr(settings, "RERANKER_MODE", "on")
    monkeypatch.setattr(settings, "RERANKER_BACKEND", "onnx")
    fake = MagicMock()
    fake.rerank = AsyncMock(return_value=RerankResult(
        ranked=[("c", 0.95), ("a", 0.10), ("b", 0.05)], backend="onnx", mode="on",
    ))
    monkeypatch.setattr(retriever, "_get_reranker", lambda: fake)

    dense = {"a": 0.50, "b": 0.50, "c": 0.50}
    out = await retriever._rank_candidates("q", _items(), dense, _rrf(), 3)
    # c 规则分最低，但 CE 高 → 总分最高
    assert out[0].id == "c"
    assert out[0].rerank_score == pytest.approx(0.95)


@PA
async def test_rerank_failure_falls_back_without_ce(retriever, monkeypatch):
    """精排异常：CE 特征缺席，剩余的规则+dense 仍给出排序，不丢卡。"""
    from src.config import settings

    monkeypatch.setattr(settings, "RERANKER_MODE", "on")
    monkeypatch.setattr(settings, "RERANKER_BACKEND", "onnx")
    fake = MagicMock()
    fake.rerank = AsyncMock(side_effect=RuntimeError("model down"))
    monkeypatch.setattr(retriever, "_get_reranker", lambda: fake)

    dense = {"a": 0.6, "b": 0.5, "c": 0.4}
    out = await retriever._rank_candidates("q", _items(), dense, _rrf(), 3)
    assert len(out) == 3
    assert all(it.rerank_score == 0.0 for it in out)


@PA
async def test_reranker_unavailable_warns_once(retriever, monkeypatch):
    from loguru import logger

    from src.rag.rerank.base import RerankerUnavailable

    from src.config import settings

    monkeypatch.setattr(settings, "RERANKER_MODE", "on")
    monkeypatch.setattr(settings, "RERANKER_BACKEND", "onnx")
    fake = MagicMock()
    fake.rerank = AsyncMock(side_effect=RerankerUnavailable("no model"))
    monkeypatch.setattr(retriever, "_get_reranker", lambda: fake)

    calls: list[str] = []
    sink_id = logger.add(lambda m: calls.append(m.record["message"]), level="WARNING")
    try:
        for _ in range(5):
            await retriever._rank_candidates("q", _items(), {}, _rrf(), 3)
    finally:
        logger.remove(sink_id)
    warnings = [m for m in calls if "精排不可用" in m]
    assert len(warnings) == 1


@PA
async def test_missing_ce_does_not_lower_score(retriever):
    """缺 CE 时按可用特征重新归一：a 的总分不应因「没有精排」被压低到 0。"""
    out = await retriever._rank_candidates("q", _items(), {"a": 0.6}, _rrf(), 1)
    assert out and out[0].id == "a"


@PA
async def test_legacy_mode_sorts_by_rule_without_ce(retriever, monkeypatch):
    """ranking.mode=legacy 时按原始规则分排序，且不计算 CE（省掉精排开销）。"""
    called = {"ce": 0}

    async def boom(*a, **k):
        called["ce"] += 1
        return {}

    monkeypatch.setattr(
        retriever, "_retrieval_config",
        lambda: MagicMock(ranking={"mode": "legacy"}),
    )
    monkeypatch.setattr(retriever, "_ce_scores", boom)

    out = await retriever._rank_candidates("q", _items(), {"c": 0.9}, _rrf(), 3)
    assert [it.id for it in out] == ["a", "b", "c"]
    assert called["ce"] == 0, "legacy 回退不应调用精排"

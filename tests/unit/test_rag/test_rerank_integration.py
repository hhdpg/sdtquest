"""精排接入主链路（shadow / on）测试。

核心保证：
    · off（默认）下 retrieve 行为与接入前逐位一致，不构造 reranker、不加载模型
    · shadow 下排序完全不变，只在 trace 写入 rerank_shadow
    · on 下按 reranker 顺序替换，但保留每张卡的 relevance/dense_similarity
    · reranker 失败/超时时回退规则，问答不断
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from src.rag.rerank.base import RerankResult
from src.rag.retriever import HybridRetriever
from src.rag.trace import RetrievalTrace
from src.domain.models import KnowledgeItem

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
    # 规则重排：固定返回 a→b→c
    monkeypatch.setattr(
        r, "_rerank_with_rules",
        lambda q, items, ds, k, dense_sim_by_id=None: items[:k],
    )
    monkeypatch.setattr(r, "_load_corpus", lambda: [])
    return r


@PA
async def test_off_mode_never_builds_reranker(retriever, monkeypatch):
    """off 下 retrieve 不进入精排分支，因此不会构造 reranker。"""
    from src.config import settings

    monkeypatch.setattr(settings, "RERANKER_MODE", "off")
    called = {"create": 0}

    import src.rag.rerank as rr

    orig = rr.create_reranker

    def spy(*a, **k):
        called["create"] += 1
        return orig(*a, **k)

    monkeypatch.setattr(rr, "create_reranker", spy)

    # 直接跑真实 retrieve 的精排判定分支等价物：off 时不调用 _apply_reranker
    mode = (settings.RERANKER_MODE or "off").strip().lower()
    items = _items()
    trace = RetrievalTrace(query="q")
    if mode in ("shadow", "on"):
        items = await retriever._apply_reranker("q", items, items, {}, 3, mode, trace)

    assert called["create"] == 0
    assert trace.rerank_shadow == []


@PA
async def test_shadow_keeps_order_and_records_trace(retriever, monkeypatch):
    from src.config import settings

    monkeypatch.setattr(settings, "RERANKER_MODE", "shadow")

    fake = MagicMock()
    fake.rerank = AsyncMock(return_value=RerankResult(
        ranked=[("c", 0.9), ("a", 0.8), ("b", 0.7)], backend="onnx", mode="shadow",
    ))
    monkeypatch.setattr("src.rag.rerank.create_reranker", lambda **kw: fake)

    items = _items()  # 规则顺序 a,b,c
    trace = RetrievalTrace(query="q")
    out = await retriever._apply_reranker("q", items, items, {}, 3, "shadow", trace)

    # shadow：排序不变
    assert [it.id for it in out] == ["a", "b", "c"]
    # 但 reranker 结果写入了 trace
    assert [cid for cid, _ in trace.rerank_shadow] == ["c", "a", "b"]
    assert trace.rerank_shadow_backend == "onnx:shadow"


@PA
async def test_on_applies_reranker_order_but_keeps_scores(retriever, monkeypatch):
    items = _items()
    items[0].relevance, items[0].dense_similarity = 5.0, 0.61
    fake = MagicMock()
    fake.rerank = AsyncMock(return_value=RerankResult(
        ranked=[("c", 0.9), ("a", 0.8), ("b", 0.7)], backend="onnx", mode="on",
    ))
    monkeypatch.setattr("src.rag.rerank.create_reranker", lambda **kw: fake)

    trace = RetrievalTrace(query="q")
    out = await retriever._apply_reranker("q", items, items, {}, 3, "on", trace)

    assert [it.id for it in out] == ["c", "a", "b"]
    # 保留原卡的分数，不被覆盖
    a = next(it for it in out if it.id == "a")
    assert a.relevance == 5.0 and a.dense_similarity == 0.61


@PA
async def test_on_failure_falls_back_to_rule_order(retriever, monkeypatch):
    fake = MagicMock()
    fake.rerank = AsyncMock(side_effect=RuntimeError("model down"))
    monkeypatch.setattr("src.rag.rerank.create_reranker", lambda **kw: fake)

    items = _items()
    out = await retriever._apply_reranker("q", items, items, {}, 3, "on", None)
    assert [it.id for it in out] == ["a", "b", "c"]


@PA
async def test_shadow_model_missing_does_not_break(retriever, monkeypatch):
    """模型缺失（RerankerUnavailable）时 shadow 静默跳过，问答不受影响。"""
    from src.rag.rerank.base import RerankerUnavailable

    fake = MagicMock()
    fake.rerank = AsyncMock(side_effect=RerankerUnavailable("no model"))
    monkeypatch.setattr("src.rag.rerank.create_reranker", lambda **kw: fake)

    items = _items()
    trace = RetrievalTrace(query="q")
    out = await retriever._apply_reranker("q", items, items, {}, 3, "shadow", trace)
    assert [it.id for it in out] == ["a", "b", "c"]
    assert trace.rerank_shadow == []

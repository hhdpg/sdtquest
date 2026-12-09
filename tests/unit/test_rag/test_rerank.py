"""精排层（rerank）契约测试：RuleReranker 与工厂。

阶段 0 的核心保证是「默认 rule/off 下行为与线上逐位一致」。
这里用随机生成的小卡片集，验证 RuleReranker 的排序与直接调用
CardScorer 的排序完全一致，防止两条路径漂移。
"""

import pytest

from src.rag.card_scoring import CardScorer, card_to_dict
from src.rag.rerank import RerankCandidate, RuleReranker, create_reranker
from src.rag.rerank.base import Reranker
from src.domain.models import KnowledgeItem
from src.domain.enums import KnowledgeType

PA = pytest.mark.asyncio


def _cards() -> list[dict]:
    return [
        {
            "card_id": "order-task-create",
            "type": "task",
            "title": "怎么下单？订单怎么创建？",
            "one_liner": "订单管理 → 新建订单，填写后提交。",
            "body": "下单流程说明。",
            "anchors": ["下单", "创建订单", "新建订单"],
            "module": "订单",
        },
        {
            "card_id": "sdt-api-create-order-fail-reasons",
            "type": "faq",
            "title": "开放接口下单失败，一般是什么原因？",
            "one_liner": "常见原因是参数、签名、月结卡三类。",
            "body": "接口报错排查。",
            "anchors": ["接口下单", "下单失败", "报错"],
            "module": "顺店通开放接口",
        },
        {
            "card_id": "settle-task-bill-export-fields",
            "type": "task",
            "title": "账单导出时想加实际重量字段，找不到怎么办？",
            "one_liner": "报表字段要在报表配置里先勾选。",
            "body": "账单导出字段配置。",
            "anchors": ["账单导出", "实际重量", "字段"],
            "module": "结算",
        },
    ]


def _candidates(cards: list[dict], sims: dict[str, float] | None = None) -> list[RerankCandidate]:
    sims = sims or {}
    return [
        RerankCandidate(card_id=c["card_id"], card=c, dense_similarity=sims.get(c["card_id"], 0.0))
        for c in cards
    ]


def test_rule_reranker_satisfies_protocol():
    r = RuleReranker()
    assert isinstance(r, Reranker)
    assert r.name == "rule"


@PA
async def test_rule_same_as_direct_scorer():
    """RuleReranker 的「过阈值前缀」必须与直接调用 CardScorer.rank 完全一致；
    阈值以下候选按原相对顺序补齐（与检索器 _rerank_with_rules 行为一致）。"""
    cards = _cards()
    query = "怎么下单"
    cands = _candidates(cards)

    called = await RuleReranker().rerank(query, cands, top_n=len(cards))

    scorer = CardScorer.from_config().fit(cards)
    expected = [(d["card_id"], float(s)) for s, d in scorer.rank(query, cards, top_k=len(cards))]

    prefix = called.ranked[:len(expected)]
    assert [cid for cid, _ in prefix] == [cid for cid, _ in expected]
    for (c1, s1), (c2, s2) in zip(prefix, expected):
        assert c1 == c2 and s1 == pytest.approx(s2)

    # 补齐部分：保持输入候选相对顺序、分数为 0
    tail = called.ranked[len(expected):]
    assert [cid for cid, _ in tail] == [
        c.card_id for c in cands if c.card_id not in {cid for cid, _ in expected}
    ]
    assert all(s == 0.0 for _, s in tail)


@PA
async def test_rule_backend_metadata():
    res = await RuleReranker().rerank("怎么下单", _candidates(_cards()), top_n=3)
    assert res.backend == "rule"
    assert res.mode == "off"
    assert res.fallback is False


@PA
async def test_rule_no_threshold_hit_falls_back_to_input_order():
    """规则分全低于阈值时，按输入顺序返回且 threshold_hit=False。"""
    cards = _cards()
    cands = _candidates(cards)
    # 与任何卡片都不相关的查询 → 规则无命中
    res = await RuleReranker().rerank("股票行情怎么样", cands, top_n=3)
    assert res.threshold_hit is False
    assert [cid for cid, _ in res.ranked] == [c.card_id for c in cands]


@PA
async def test_rule_empty_candidates():
    res = await RuleReranker().rerank("怎么下单", [], top_n=3)
    assert res.ranked == []
    assert res.threshold_hit is False


@PA
async def test_rule_uses_corpus_provider_for_idf():
    """传入 corpus_provider 时 IDF 基于全库，不改变排序口径。"""
    cards = _cards()
    res = await RuleReranker(corpus_provider=lambda: cards).rerank(
        "怎么下单", _candidates(cards), top_n=3
    )
    assert res.ranked[0][0] == "order-task-create"


def test_factory_default_follows_config():
    """默认后端由配置决定（2026-12-08 起为 onnx）；显式 rule 仍可用。"""
    from src.config import settings

    assert isinstance(create_reranker("rule"), RuleReranker)
    expected = (settings.RERANKER_BACKEND or "rule").strip().lower()
    if expected == "rule":
        assert isinstance(create_reranker(), RuleReranker)


def test_factory_unknown_backend_raises():
    with pytest.raises(ValueError, match="不支持"):
        create_reranker("not-a-backend")


@PA
async def test_rule_accepts_knowledge_item_via_card_to_dict():
    """从 KnowledgeItem 适配出的卡片 dict 也能被规则后端处理。"""
    item = KnowledgeItem(
        id="order-task-create",
        type=KnowledgeType.PAGE,
        title="怎么下单？订单怎么创建？",
        content="订单管理 → 新建订单。",
        tags=["下单", "创建订单"],
        module="订单",
    )
    cand = RerankCandidate(card_id=item.id, card=card_to_dict(item), dense_similarity=0.6)
    res = await RuleReranker().rerank("怎么下单", [cand], top_n=1)
    assert res.ranked[0][0] == "order-task-create"


@PA
async def test_rule_matches_live_rerank_on_same_pool(monkeypatch):
    """同一候选池上，RuleReranker 与检索器 _rerank_with_rules 逐位一致。

    这是阶段 0 的核心约束：契约化不得改变线上排序。用真实检索器的
    重排函数（mock 掉向量库与语料）与 RuleReranker 对比。
    """
    from unittest.mock import MagicMock

    from src.rag.retriever import HybridRetriever

    cards = _cards()
    # 全库原始卡片优先打分：给每张卡补全 one_liner 等字段
    retriever = HybridRetriever(
        vectorstore=MagicMock(), embedding=MagicMock(),
    )
    retriever._load_corpus = lambda: cards  # type: ignore[assignment]

    # 构造候选 KnowledgeItem（顺序 = RRF 候选池顺序）
    items = []
    sims = {}
    for i, c in enumerate(cards):
        it = KnowledgeItem(
            id=c["card_id"], type=KnowledgeType.MANUAL, title=c["title"],
            content=c["one_liner"], one_liner=c["one_liner"], module=c["module"],
            tags=c["anchors"],
        )
        it.dense_similarity = 0.6 - i * 0.05
        sims[it.id] = it.dense_similarity
        items.append(it)

    query = "怎么下单"
    live = retriever._rerank_with_rules(
        query, list(items), [(it, it.dense_similarity) for it in items],
        top_k=len(items), dense_sim_by_id=sims,
    )
    live_ids = [x.id for x in live]

    cands = [
        RerankCandidate(card_id=c["card_id"], card=c, dense_similarity=sims[c["card_id"]])
        for c in cards
    ]
    rr = await RuleReranker(corpus_provider=lambda: cards).rerank(
        query, cands, top_n=len(cards)
    )
    assert [cid for cid, _ in rr.ranked] == live_ids

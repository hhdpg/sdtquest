"""BM25 稀疏检索单测（#12）。

用手算小语料验证 Okapi BM25 公式，再覆盖召回/排序/过滤语义。
"""

import math

import pytest

from src.rag.bm25 import BM25Index
from src.rag.keywords import tokenize


def _card(cid, title="", one_liner="", body="", anchors=None, module="", type="task", detail=""):
    return {
        "card_id": cid, "title": title, "one_liner": one_liner, "body": body,
        "anchors": anchors or [], "module": module, "type": type, "detail": detail,
    }


def test_idf_and_score_match_formula():
    """两卡小语料：手算 BM25 分与实现一致。"""
    cards = [
        _card("a", title="导出报表"),
        _card("b", title="导入报表"),
    ]
    # 只用 title、权重 1，避免字段重复带来的干扰
    idx = BM25Index(cards, tokenize=tokenize, k1=1.5, b=0.75,
                    field_weights={"title": 1.0})

    toks_a = tokenize("导出报表")
    # 文档长度
    assert idx._doc_len["a"] == len(toks_a)
    avgdl = idx.avgdl
    # 「导出」的 df=1（只有 a），idf = ln((2-1+0.5)/(1+0.5)+1)
    idf = math.log((2 - 1 + 0.5) / (1 + 0.5) + 1)
    tf = toks_a.count("导出")
    norm = 1 - 0.75 + 0.75 * (idx._doc_len["a"] / avgdl)
    expect = idf * tf * (1.5 + 1) / (tf + 1.5 * norm)
    score = dict(idx.score(tokenize("导出报表")))["a"]
    # 「导出报表」还含「报表」等 token，这里只校验「导出」项不小于手算值
    assert score >= expect - 1e-9

    scores = dict(idx.score(tokenize("导出")))
    assert scores["a"] == pytest.approx(
        idf * tf * (1.5 + 1) / (tf + 1.5 * norm)
    )
    assert "b" not in scores


def test_common_token_has_lower_idf():
    cards = [_card(f"c{i}", title="报表说明") for i in range(5)]
    cards.append(_card("rare", title="体积说明"))
    idx = BM25Index(cards, tokenize=tokenize, field_weights={"title": 1.0})
    assert idx._idf("体积") > idx._idf("报表")


def test_search_returns_matching_cards_desc():
    cards = [
        _card("body_hit", title="其他", body="报表里可以配置体积字段"),
        _card("title_hit", title="体积怎么填", body="在订单里"),
        _card("none", title="无关内容", body="打印设置"),
    ]
    idx = BM25Index(cards, tokenize=tokenize)
    hits = idx.search(tokenize("体积"), top_k=2)
    ids = [cid for cid, _ in hits]
    # 标题命中（权重 3）应排在正文命中（权重 1）之前
    assert ids[0] == "title_hit"
    assert "none" not in ids


def test_search_no_match_returns_empty():
    idx = BM25Index([_card("a", title="创建订单")], tokenize=tokenize)
    assert idx.search(tokenize("股票 天气"), top_k=5) == []


def test_search_empty_query():
    idx = BM25Index([_card("a", title="创建订单")], tokenize=tokenize)
    assert idx.search([], top_k=5) == []


def test_filters_scalar_and_list():
    cards = [
        _card("a", title="创建订单", type="task"),
        _card("b", title="创建订单", type="rule"),
    ]
    idx = BM25Index(cards, tokenize=tokenize)
    only_task = [cid for cid, _ in idx.search(tokenize("创建订单"), filters={"type": "task"})]
    assert only_task == ["a"]
    in_both = [
        cid for cid, _ in idx.search(tokenize("创建订单"), filters={"type": ["task", "rule"]})
    ]
    assert set(in_both) == {"a", "b"}


def test_large_noise_set_does_not_truncate_target():
    """回归：泛词命中集很大时目标卡不能被截断（旧 fetch-limit 问题）。"""
    noise = [_card(f"n{i:03d}", title="下单流程说明", body="下单") for i in range(200)]
    target = _card("target", title="安踏接口下单月结配置", body="密钥认证 增值服务")
    idx = BM25Index(noise + [target], tokenize=tokenize)
    hits = idx.search(tokenize("密钥认证 增值服务"), top_k=5)
    assert "target" in [cid for cid, _ in hits]


def test_detail_is_indexed():
    """detail 内容参与 BM25（长知识可被字面召回）。"""
    cards = [
        _card("short", title="月结说明"),
        _card("long", title="月结说明", detail="## 月结验证\n校验月结卡号是否绑定成功"),
    ]
    idx = BM25Index(cards, tokenize=tokenize)
    hits = [cid for cid, _ in idx.search(tokenize("月结验证"), top_k=2)]
    assert hits[0] == "long"


def test_empty_corpus():
    idx = BM25Index([], tokenize=tokenize)
    assert idx.n_docs == 0
    assert idx.score(tokenize("任何")) == []

"""OnnxReranker 测试（阶段 1）。

不依赖真实模型文件：用假 session/tokenizer 验证
    · 模型缺失时抛 RerankerUnavailable（调用方据此回退规则）
    · 推理异常时内部回退为输入顺序、fallback=True，不向上抛
    · 文档构造用 title+body，且优先回查全库原始卡片
    · 有模型时按分数降序、取 top_n
"""

import pytest

from src.rag.rerank.base import RerankCandidate, RerankerUnavailable
from src.rag.rerank.onnx import OnnxReranker

PA = pytest.mark.asyncio


def _cands() -> list[RerankCandidate]:
    return [
        RerankCandidate(card_id="a", card={"title": "怎么下单", "body": "订单管理 → 新建订单"},
                        dense_similarity=0.6),
        RerankCandidate(card_id="b", card={"title": "账单导出", "body": "报表配置里勾选字段"},
                        dense_similarity=0.5),
    ]


def test_missing_model_dir_raises(tmp_path):
    r = OnnxReranker(model_dir=tmp_path / "nope")
    with pytest.raises(RerankerUnavailable):
        r._ensure_loaded()


def test_missing_onnx_file_raises(tmp_path):
    (tmp_path / "tokenizer.json").write_text("{}")
    r = OnnxReranker(model_dir=tmp_path)
    with pytest.raises(RerankerUnavailable, match="未找到 ONNX"):
        r._ensure_loaded()


@PA
async def test_unavailable_propagates_so_caller_can_fallback(tmp_path):
    """模型缺失时 RerankerUnavailable 必须向上抛（规则回退由上层决定）。"""
    r = OnnxReranker(model_dir=tmp_path / "nope")
    with pytest.raises(RerankerUnavailable):
        await r.rerank("怎么下单", _cands(), top_n=2)


@PA
async def test_inference_error_falls_back(monkeypatch, tmp_path):
    """推理异常内部回退输入顺序、fallback=True，不向上抛。"""
    r = OnnxReranker(model_dir=tmp_path)
    monkeypatch.setattr(r, "_ensure_loaded", lambda: None)

    def boom(query, docs):
        raise RuntimeError("boom")

    monkeypatch.setattr(r, "_score_batch_sync", boom)
    res = await r.rerank("怎么下单", _cands(), top_n=2)
    assert res.fallback is True
    assert [cid for cid, _ in res.ranked] == ["a", "b"]
    assert res.backend == "onnx"


@PA
async def test_scores_sorted_desc(monkeypatch, tmp_path):
    """按分数降序返回，取 top_n。"""
    r = OnnxReranker(model_dir=tmp_path)
    monkeypatch.setattr(r, "_ensure_loaded", lambda: None)
    # a 分低、b 分高 → 期望 b 在前
    monkeypatch.setattr(r, "_score_batch_sync", lambda q, docs: [0.1, 0.9])
    res = await r.rerank("怎么下单", _cands(), top_n=2)
    assert [cid for cid, _ in res.ranked] == ["b", "a"]
    assert res.fallback is False


def test_doc_text_uses_title_and_body():
    r = OnnxReranker(doc_max_chars=400, max_length=256)
    text = r._doc_text({"title": "T标题", "body": "B正文", "one_liner": "OL", "anchors": ["x"]})
    assert "T标题" in text and "B正文" in text
    assert "OL" not in text  # one_liner 不进文档（实测稀释相关性）


def test_doc_text_includes_detail_and_anchors_within_budget():
    r = OnnxReranker(doc_max_chars=60, max_length=256)
    text = r._doc_text({
        "title": "标题",
        "body": "正文内容",
        "anchors": ["别名一", "别名二"],
        "detail": "详情" * 50,
    })
    assert "别名一" in text and "别名二" in text
    assert "详情" in text
    assert len(text) <= 60


def test_doc_text_truncates_to_budget():
    r = OnnxReranker(doc_max_chars=10, max_length=256)
    text = r._doc_text({"title": "0123456789abcdef", "body": "正文"})
    assert len(text) == 10


@PA
async def test_corpus_provider_overrides_candidate_card(monkeypatch, tmp_path):
    """传 corpus_provider 时按 card_id 回查原始卡片构造文档。"""
    r = OnnxReranker(model_dir=tmp_path, corpus_provider=lambda: [
        {"card_id": "a", "title": "原始标题A", "body": "原始正文A"},
    ])
    monkeypatch.setattr(r, "_ensure_loaded", lambda: None)
    captured = {}

    def fake_score(q, docs):
        captured["docs"] = docs
        return [0.5, 0.5]

    monkeypatch.setattr(r, "_score_batch_sync", fake_score)
    await r.rerank("q", _cands(), top_n=2)
    assert "原始正文A" in captured["docs"][0]
    # 未命中 corpus 的 b 用候选自带 card
    assert "报表配置" in captured["docs"][1]


@PA
async def test_empty_candidates(tmp_path):
    res = await OnnxReranker(model_dir=tmp_path).rerank("q", [], top_n=5)
    assert res.ranked == []
    assert res.threshold_hit is False

"""多视角索引与分块的单测。"""

import pytest

from src.domain.models import CardView, KnowledgeItem
from src.rag.chunking import chunk_text
from src.rag.retriever import HybridRetriever


def _card(**overrides) -> dict:
    """构造一张最小合法卡片。"""
    card = {
        "card_id": "order-flow-approval",
        "type": "flow",
        "title": "订单审批流程是怎样的？",
        "one_liner": "命中审批规则就进待审批，通过后才下单。",
        "body": "【流程】下单 → 待审批 → 审批通过 → 下单。",
        "anchors": ["订单审批", "审批流程", "待审批"],
        "module": "订单",
        "expires_at": "2027-05-24",
    }
    card.update(overrides)
    return card


class TestChunkText:
    """分块函数测试。"""

    def test_empty_returns_empty(self):
        assert chunk_text("") == []
        assert chunk_text("   ") == []

    def test_short_text_single_chunk(self):
        chunks = chunk_text("这是一段很短的说明。")
        assert len(chunks) == 1
        assert chunks[0].index == 0

    def test_markdown_heading_splits(self):
        text = (
            "## 规则匹配\n按成本类型、订单类型匹配审批规则。\n\n"
            "## 超时驳回\n超过 24 小时自动驳回，订单终止。\n"
        )
        chunks = chunk_text(text)
        assert len(chunks) == 2
        assert chunks[0].title == "规则匹配"
        assert chunks[1].title == "超时驳回"

    def test_nested_heading_path(self):
        text = (
            "## 审批\n总述。\n\n"
            "### 维度一\n成本类型为月结时要月结卡号。\n"
        )
        chunks = chunk_text(text)
        titles = [c.title for c in chunks]
        assert "审批 › 维度一" in titles

    def test_long_text_is_bounded(self):
        # 无空行、无标题的连续长文本，应切多块且每块 ≤ max_chars + overlap
        text = "很长的段落内容。" * 200
        max_chars = 300
        chunks = chunk_text(text, max_chars=max_chars, overlap=40)
        assert len(chunks) > 1
        for c in chunks:
            # 允许 overlap 叠加，但不应远超大块
            assert len(c.text) <= max_chars + 40 + 50

    def test_overlap_keeps_context(self):
        text = "第一段内容。" * 60 + "\n\n" + "第二段内容。" * 60
        chunks = chunk_text(text, max_chars=200, overlap=20)
        assert len(chunks) >= 2

    def test_overlap_does_not_cross_sections(self):
        # 跨小节不能携带上一节的尾部，否则块会串味
        text = (
            "## 月结账号\n" + "月结内容。" * 40 + "\n\n"
            "## 企业微信授权\n" + "企微内容。" * 40
        )
        chunks = chunk_text(text, max_chars=200, overlap=30)
        wecom_chunks = [c for c in chunks if c.title == "企业微信授权"]
        assert wecom_chunks
        for c in wecom_chunks:
            assert "月结内容" not in c.text


class TestAggregateDenseByCard:
    """多视角 Dense 结果按 card 聚合（视图名次 RRF）。"""

    def test_dedup_by_card_keeps_best_sim(self):
        items = [
            (KnowledgeItem(id="a", title="A", content="qa", view="qa"), 0.50),
            (KnowledgeItem(id="a", title="A", content="d", view="detail", chunk_index=0), 0.62),
            (KnowledgeItem(id="b", title="B", content="s", view="summary"), 0.55),
        ]
        ranked = HybridRetriever._aggregate_dense_by_card(items)
        ids = [it.id for it, _ in ranked]
        assert sorted(ids) == ["a", "b"]
        # a 保留最高分 0.62
        sim = next(s for it, s in ranked if it.id == "a")
        assert sim == pytest.approx(0.62)

    def test_highest_similarity_wins_over_view_count(self):
        # 排序以最高视图相似度为主：b 单视图 0.72 > a 最高 0.70，
        # 不应因为 a 视图数量多就反超（旧 RRF 累加策略的缺陷）。
        items = [
            (KnowledgeItem(id="a", title="A", content="qa", view="qa"), 0.70),
            (KnowledgeItem(id="b", title="B", content="qa", view="qa"), 0.72),
            (KnowledgeItem(id="a", title="A", content="s", view="summary"), 0.68),
            (KnowledgeItem(id="a", title="A", content="d", view="detail", chunk_index=0), 0.66),
        ]
        ranked = HybridRetriever._aggregate_dense_by_card(items)
        assert ranked[0][0].id == "b"

    def test_tie_broken_by_view_count(self):
        # 最高分相同时，多视图命中者靠前（一致命中是更强的证据）
        items = [
            (KnowledgeItem(id="a", title="A", content="qa", view="qa"), 0.70),
            (KnowledgeItem(id="b", title="B", content="qa", view="qa"), 0.70),
            (KnowledgeItem(id="a", title="A", content="d", view="detail", chunk_index=0), 0.69),
        ]
        ranked = HybridRetriever._aggregate_dense_by_card(items)
        assert ranked[0][0].id == "a"

    def test_detail_hits_collected_sorted(self):
        items = [
            (KnowledgeItem(id="a", title="A", content="c2", view="detail", chunk_index=2), 0.60),
            (KnowledgeItem(id="a", title="A", content="qa", view="qa"), 0.70),
            (KnowledgeItem(id="a", title="A", content="c0", view="detail", chunk_index=0), 0.55),
        ]
        ranked = HybridRetriever._aggregate_dense_by_card(items)
        a = next(it for it, _ in ranked if it.id == "a")
        assert a.detail_hits == ["c0", "c2"]

    def test_empty(self):
        assert HybridRetriever._aggregate_dense_by_card([]) == []


class TestBuildViews:
    """build_views 产出三类视图。"""

    def test_has_three_view_types(self):
        from src.rag.card_loader import build_views

        views = build_views(_card())
        kinds = {v.view for v in views}
        assert kinds == {"qa", "summary", "detail"}

    def test_vector_id_format(self):
        from src.rag.card_loader import build_views

        views = build_views(_card())
        for v in views:
            assert v.validate() == [], v.validate()
            assert v.vector_id.startswith("order-flow-approval#")

    def test_qa_view_has_question_patterns(self):
        from src.rag.card_loader import build_views

        card = _card(question_patterns=["为什么我的单一直在待审批"])
        qa = next(v for v in build_views(card) if v.view == "qa")
        assert "为什么我的单一直在待审批" in qa.text

    def test_qa_view_has_error_signatures(self):
        # 用户直接粘贴报错来问时，报错原文必须在 qa 视图里才能被召回
        from src.rag.card_loader import build_views

        card = _card(error_signatures=["当前时间不在店铺配送时间内，请更改"])
        views = build_views(card)
        qa = next(v for v in views if v.view == "qa")
        assert "当前时间不在店铺配送时间内" in qa.text
        assert "当前时间不在店铺配送时间内" in qa.metadata.get("error_signatures", "")

    def test_detail_view_falls_back_to_body(self):
        from src.rag.card_loader import build_views

        views = build_views(_card())  # 无 detail
        detail_views = [v for v in views if v.view == "detail"]
        assert len(detail_views) >= 1
        assert "流程" in detail_views[0].text

    def test_detail_view_used_when_present(self):
        from src.rag.card_loader import build_views

        card = _card(detail="## 细节\n这是详情层的内容。")
        views = build_views(card)
        detail_text = "\n".join(v.text for v in views if v.view == "detail")
        assert "这是详情层的内容" in detail_text

    def test_metadata_complete(self):
        from src.rag.card_loader import build_views

        for v in build_views(_card()):
            assert v.metadata["card_id"] == "order-flow-approval"
            assert "view" in v.metadata
            assert "chunk_index" in v.metadata


class TestCardViewModel:
    """CardView 校验。"""

    def test_valid(self):
        v = CardView(vector_id="a#qa", card_id="a", view="qa", text="x")
        assert v.validate() == []

    def test_bad_view(self):
        v = CardView(vector_id="a#xx", card_id="a", view="xx", text="x")
        assert any("视图" in e for e in v.validate())

    def test_prefix_mismatch(self):
        v = CardView(vector_id="b#qa", card_id="a", view="qa", text="x")
        assert any("前缀" in e for e in v.validate())


class TestSummaryIncludesDetailHead:
    """#13：summary 视图追加 detail 前 200 字，长知识在摘要侧也能召回。"""

    def test_summary_contains_detail_head(self):
        from src.rag.card_loader import build_views

        card = _card(detail="## 月结验证\n校验月结卡号是否绑定成功后再下单。")
        summary = next(v for v in build_views(card) if v.view == "summary")
        assert "校验月结卡号是否绑定成功" in summary.text

    def test_summary_detail_head_truncated_to_200(self):
        from src.rag.card_loader import build_views

        long_detail = "细" * 500
        card = _card(detail=long_detail)
        summary = next(v for v in build_views(card) if v.view == "summary")
        assert "细" * 200 in summary.text
        assert "细" * 201 not in summary.text

    def test_summary_without_detail_unchanged(self):
        from src.rag.card_loader import build_views

        card = _card()  # 无 detail
        summary = next(v for v in build_views(card) if v.view == "summary")
        assert "【待补" not in summary.text

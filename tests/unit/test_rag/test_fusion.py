"""fusion 模块单测（从 HybridRetriever 抽出的纯函数）。"""

from src.domain.enums import KnowledgeType
from src.domain.models import KnowledgeItem
from src.rag.fusion import aggregate_dense_by_card, rrf_merge


def make_item(id: str, **kw) -> KnowledgeItem:
    return KnowledgeItem(id=id, type=KnowledgeType.MANUAL, title="t", content="c", **kw)


class TestRRFMerge:
    def test_single_list(self):
        out = rrf_merge(60, [make_item("a"), make_item("b"), make_item("c")])
        assert [it.id for it, _ in out] == ["a", "b", "c"]
        assert out[0][1] > out[1][1] > out[2][1]

    def test_two_lists_promote_overlap(self):
        out = rrf_merge(60, [make_item("a"), make_item("b")], [make_item("b"), make_item("c")])
        # b 在两路都出现，分数最高
        assert out[0][0].id == "b"

    def test_empty(self):
        assert rrf_merge(60, [], []) == []

    def test_deduplicates(self):
        item = make_item("x")
        out = rrf_merge(60, [item], [item])
        assert len(out) == 1


class TestAggregate:
    def test_highest_view_wins(self):
        a_qa = make_item("a", view="qa")
        a_det = make_item("a", view="detail")
        a_det.chunk_index = 0
        a_det.content = "细节块"
        b = make_item("b", view="qa")
        ranked = aggregate_dense_by_card([(a_qa, 0.7), (b, 0.6), (a_det, 0.55)])
        # a 取最高分 0.7，排第一
        assert ranked[0][0].id == "a"
        assert ranked[0][1] == 0.7
        # detail 命中块被回填
        assert ranked[0][0].detail_hits == ["细节块"]

    def test_empty(self):
        assert aggregate_dense_by_card([]) == []

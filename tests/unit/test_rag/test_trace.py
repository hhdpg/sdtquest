"""分阶段检索 trace 单元测试。"""

from src.rag.trace import TOP_N, RetrievalTrace


class TestRetrievalTrace:
    def test_rank_of_reports_each_stage(self):
        t = RetrievalTrace(query="怎么开单")
        t.dense = [("a", 0.5), ("b", 0.4), ("gold", 0.3)]
        t.sparse = ["gold"]
        t.rrf = ["a", "gold"]
        t.rerank = [("a", 9.0, 0.5), ("gold", 0.0, 0.3)]
        t.prompt_cards = ["gold"]

        rank = t.rank_of("gold")

        assert rank == {"dense": 3, "sparse": 1, "rrf": 2, "rerank": 2, "prompt": 1}

    def test_rank_of_missing_card(self):
        t = RetrievalTrace(query="q")
        t.dense = [("a", 0.5)]
        assert t.rank_of("nope") == {}

    def test_to_dict_truncates_and_rounds(self):
        t = RetrievalTrace(query="q")
        t.dense = [(f"c{i}", 0.123456 + i) for i in range(TOP_N + 10)]
        d = t.to_dict()

        assert len(d["dense"]) == TOP_N
        assert d["dense"][0][1] == 0.1235  # 保留 4 位

    def test_to_dict_is_json_serializable(self):
        import json

        t = RetrievalTrace(query="q", category="general")
        t.dense = [("a", 0.5)]
        t.rerank = [("a", 3.0, 0.5)]
        json.dumps(t.to_dict())  # 不抛异常即可

    def test_empty_trace_defaults(self):
        d = RetrievalTrace().to_dict()
        assert d["dense"] == [] and d["rerank"] == []
        assert d["prompt_truncated"] is False

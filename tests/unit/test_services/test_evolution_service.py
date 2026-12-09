"""EvolutionService 自我进化洞察单测。

覆盖:
- 未命中分型统计
- 洞察报告：无误伤/无缺知时正常、两类都有时分别列出
- 用户反馈汇总
- 主题聚类
"""

from unittest.mock import MagicMock

import pytest

from src.services.evolution_service import EvolutionService


@pytest.fixture
def repo() -> MagicMock:
    r = MagicMock()
    r.no_match_breakdown = MagicMock(return_value={})
    r.list_no_match = MagicMock(return_value=[])
    r.list_useless_feedback = MagicMock(return_value=[])
    return r


@pytest.fixture
def service(repo) -> EvolutionService:
    return EvolutionService(question_repo=repo)


class TestBreakdown:
    def test_returns_repo_data(self, service, repo) -> None:
        repo.no_match_breakdown.return_value = {"refusal": 3, "gap": 5}
        assert service.breakdown(days=7) == {"refusal": 3, "gap": 5}


class TestInsightReport:
    def test_empty_report(self, service, repo) -> None:
        repo.no_match_breakdown.return_value = {}
        report = service.build_insight_report(days=1)
        assert "没有未命中" in report

    def test_lists_refusal_and_gap(self, service, repo) -> None:
        repo.no_match_breakdown.return_value = {"refusal": 2, "gap": 1}
        repo.list_no_match.side_effect = lambda days, limit, reason=None: (
            [{"question": "IP 被拉黑", "answer": "没资料", "no_match_reason": "refusal",
              "feedback": None, "created_at": "2026-11-30"}]
            if reason == "refusal"
            else [{"question": "小程序登不上", "answer": "没资料",
                   "no_match_reason": "gap", "feedback": None, "created_at": "2026-11-30"}]
            if reason == "gap"
            else []
        )
        report = service.build_insight_report(days=1)
        assert "误伤" in report
        assert "IP 被拉黑" in report
        assert "小程序登不上" in report
        assert "补卡片" in report or "补知识" in report

    def test_feedback_summary(self, service, repo) -> None:
        repo.no_match_breakdown.return_value = {"gap": 2}
        repo.list_no_match.side_effect = lambda days, limit, reason=None: (
            []
            if reason
            else [
                {"question": "q1", "answer": "", "no_match_reason": "gap",
                 "feedback": "resolved", "created_at": "x"},
                {"question": "q2", "answer": "", "no_match_reason": "gap",
                 "feedback": "useless", "created_at": "x"},
            ]
        )
        report = service.build_insight_report(days=1)
        assert "已解决" in report
        assert "没用" in report

    def test_success_but_useless_listed(self, service, repo) -> None:
        """success 但被标「没用」要单独成节

        回归：反馈只统计未命中记录时，「答非所问 / 太简陋」
        这类问题永远不会出现在洞察报告里。
        """
        repo.no_match_breakdown.return_value = {}
        repo.list_no_match.return_value = []
        repo.list_useless_feedback.return_value = [
            {"question": "怎么配置审批", "answer": "去页面看看", "status": "success",
             "no_match_reason": "", "feedback": "useless", "created_at": "x"},
        ]

        report = service.build_insight_report(days=1)

        assert "答非所问" in report
        assert "怎么配置审批" in report


class TestTopThemes:
    def test_repeated_prefix_grouped(self) -> None:
        items = [
            {"question": "怎么创建订单"},
            {"question": "怎么创建订单啊"},
            {"question": "库存怎么管理"},
        ]
        themes = EvolutionService._top_themes(items)
        assert themes
        assert any(count >= 2 for _, count in themes)

    def test_single_occurrence_filtered(self) -> None:
        items = [{"question": "完全不一样的问题"}]
        assert EvolutionService._top_themes(items) == []


class TestLowRelevanceSection:
    def test_low_relevance_listed_with_hint(self, repo) -> None:
        """low_relevance 要独立成节，并提示「改老卡」而非补卡。

        回归：旧版报告只分 refusal/gap，low_relevance 是「改 anchors
        就能救」的最大头，却被漏掉。
        """
        repo.no_match_breakdown.return_value = {"low_relevance": 2}
        repo.list_no_match.side_effect = (
            lambda days, limit, reason=None: [
                {"question": "怎么新建订单", "answer": "", "no_match_reason": "low_relevance",
                 "feedback": None, "created_at": "x"},
            ] if reason == "low_relevance" else []
        )
        repo.list_useless_feedback.return_value = []
        service = EvolutionService(question_repo=repo)

        report = service.build_insight_report(days=1)

        assert "候选不准" in report
        assert "改进老卡" in report
        assert "怎么新建订单" in report


class TestSimilarHint:
    def test_no_cards_dir_returns_empty(self, repo) -> None:
        """未配置卡目录时不应报错，旁证为空串。"""
        service = EvolutionService(question_repo=repo)
        assert service._similar_hint("怎么下单") == ""

    def test_nonexistent_dir_returns_empty(self, repo, tmp_path) -> None:
        service = EvolutionService(question_repo=repo, cards_dir=tmp_path / "nope")
        assert service._similar_hint("怎么下单") == ""

    def test_matches_existing_card(self, repo, tmp_path) -> None:
        """库里有对应卡时，应给出「疑似已有卡」提示（避免重复补卡）。"""
        (tmp_path / "card.yaml").write_text(
            "card_id: order-task-create\n"
            "type: task\n"
            "title: 怎么下单\n"
            "one_liner: 进入订单页新建订单\n"
            "body: 新建订单并提交\n"
            "anchors: [下单, 新建订单, 创建订单]\n"
            "module: 订单\n",
            encoding="utf-8",
        )
        service = EvolutionService(question_repo=repo, cards_dir=tmp_path)

        hint = service._similar_hint("怎么下单")

        assert "疑似已有卡" in hint
        assert "order-task-create" in hint


class TestSemanticClusters:
    def test_fallback_prefix_without_embedding(self, repo) -> None:
        """无 embedding 服务时回退前缀聚类，且不抛错。"""
        service = EvolutionService(question_repo=repo)
        items = [{"question": "怎么创建订单"}, {"question": "怎么创建订单啊"}]
        themes = service._cluster_themes(items)
        assert themes
        assert any(count >= 2 for _, count in themes)

    def test_embedding_merges_paraphrases(self, repo) -> None:
        """embedding 可用时，同义但前缀不同的问法应归为一簇。"""
        class FakeEmbedding:
            async def embed_documents(self, texts):
                # 语义相近的问题返回相近向量（模拟 bge-m3）
                table = {
                    "怎么下单": [1.0, 0.0, 0.0],
                    "如何新建订单": [0.98, 0.19, 0.0],
                    "发票怎么开": [0.0, 1.0, 0.0],
                }
                return [table[t] for t in texts]

        service = EvolutionService(question_repo=repo, embedding_service=FakeEmbedding())
        items = [
            {"question": "怎么下单"},
            {"question": "如何新建订单"},
            {"question": "发票怎么开"},
        ]

        themes = service._cluster_themes(items)

        # 「怎么下单」与「如何新建订单」应合并为 2 次，且代表为高频/首个说法
        assert ("怎么下单", 2) in themes
        assert all(not (t == "如何新建订单" and c == 2) for t, c in themes)

    def test_embedding_failure_falls_back(self, repo) -> None:
        """embedding 抛错时回退前缀聚类，报告不中断。"""
        class BrokenEmbedding:
            async def embed_documents(self, texts):
                raise RuntimeError("model down")

        service = EvolutionService(question_repo=repo, embedding_service=BrokenEmbedding())
        items = [{"question": "怎么创建订单"}, {"question": "怎么创建订单啊"}]
        themes = service._cluster_themes(items)
        assert themes  # 回退前缀聚类仍产出结果

    def test_report_inside_running_loop(self, repo) -> None:
        """在已运行的事件循环里调用报告，语义聚类不能用 asyncio.run 崩掉。

        回归：AsyncIOScheduler 直接调用 build_insight_report 时，
        线程内已有运行中的循环，asyncio.run 会抛 RuntimeError。
        """
        import asyncio

        class FakeEmbedding:
            async def embed_documents(self, texts):
                return [[1.0, 0.0] for _ in texts]

        repo.no_match_breakdown.return_value = {"gap": 2}
        repo.list_no_match.return_value = [
            {"question": "怎么下单", "answer": "", "no_match_reason": "gap",
             "feedback": None, "created_at": "x"},
            {"question": "如何新建订单", "answer": "", "no_match_reason": "gap",
             "feedback": None, "created_at": "x"},
        ]
        repo.list_useless_feedback.return_value = []
        service = EvolutionService(question_repo=repo, embedding_service=FakeEmbedding())

        async def _call():
            # 在运行中的循环里同步调用公开接口，不能抛异常
            return service.build_insight_report(days=1)

        report = asyncio.run(_call())
        assert "知识库洞察" in report
        assert "怎么下单" in report

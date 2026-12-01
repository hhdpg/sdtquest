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

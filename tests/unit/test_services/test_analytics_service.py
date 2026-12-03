"""AnalyticsService 统计口径测试。"""

from unittest.mock import MagicMock

import pytest

from src.domain.enums import AnswerStatus, QuestionCategory
from src.services.analytics_service import AnalyticsService


def _answer(confidence: float = 0.8, status: AnswerStatus = AnswerStatus.SUCCESS):
    a = MagicMock()
    a.confidence = confidence
    a.status = status
    a.is_successful.return_value = status == AnswerStatus.SUCCESS
    return a


class TestAnalyticsSatisfaction:
    """真实反馈口径测试：满意度来自用户反馈，而非假置信度。"""

    @pytest.fixture
    def repo(self):
        repo = MagicMock()
        repo.count_by_category.return_value = {QuestionCategory.OPERATION_GUIDE: 3}
        repo.find_recent.return_value = [
            (MagicMock(), _answer(0.9)),
            (MagicMock(), _answer(0.9)),
            (MagicMock(), _answer(0.9)),
        ]
        return repo

    @pytest.mark.asyncio
    async def test_satisfaction_from_feedback(self, repo):
        repo.feedback_stats.return_value = {
            "resolved": 3, "useless": 1, "with_feedback": 4, "total": 10,
        }
        svc = AnalyticsService(question_repo=repo)
        summary = await svc.get_summary(days=7)
        assert summary["satisfaction_rate"] == 0.75
        assert summary["feedback_count"] == 4

    @pytest.mark.asyncio
    async def test_no_feedback_zero_satisfaction(self, repo):
        repo.feedback_stats.return_value = {
            "resolved": 0, "useless": 0, "with_feedback": 0, "total": 5,
        }
        svc = AnalyticsService(question_repo=repo)
        summary = await svc.get_summary(days=7)
        assert summary["satisfaction_rate"] == 0.0
        assert summary["feedback_count"] == 0

    @pytest.mark.asyncio
    async def test_repo_without_feedback_stats(self, repo):
        """老仓储没有 feedback_stats 时不报错，满意度记 0"""
        del repo.feedback_stats
        svc = AnalyticsService(question_repo=repo)
        summary = await svc.get_summary(days=7)
        assert summary["satisfaction_rate"] == 0.0
        assert summary["feedback_count"] == 0

    @pytest.mark.asyncio
    async def test_report_shows_satisfaction(self, repo):
        repo.feedback_stats.return_value = {
            "resolved": 3, "useless": 1, "with_feedback": 4, "total": 10,
        }
        repo.get_top_questions.return_value = []
        repo.find_unanswered.return_value = []
        svc = AnalyticsService(question_repo=repo)
        report = await svc.generate_daily_report(days=1)
        assert "用户满意度" in report
        assert "75.00%" in report

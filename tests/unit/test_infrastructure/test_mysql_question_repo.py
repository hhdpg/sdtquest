"""MySQL 问答仓储与读源切换测试。

不连真实 MySQL：mock `_conn` 返回内存 SQLite 兼容层不现实（方言不同），
因此这里聚焦「纯函数与装配逻辑」：
    · dashboard_stats 空结构形状
    · _row_to_question_answer 字段映射（dict 行）
    · _create_question_repo 的读源选择与回退
真实 MySQL 读写由端到端脚本覆盖。
"""

from datetime import datetime

import pytest

from src.infrastructure.repositories.mysql_question_repo import MySQLQuestionRepository
from src.infrastructure.repositories.question_repo import _empty_dashboard


def test_empty_dashboard_shape():
    d = _empty_dashboard()
    assert d["available"] is False
    assert d["summary"]["total"] == 0
    for k in ("by_day", "top_questions", "unanswered"):
        assert d[k] == []
    for k in ("categories", "no_match_reason", "feedback"):
        assert d[k] == {}


def test_row_mapping_full_fields():
    repo = MySQLQuestionRepository()
    row = {
        "record_id": "rid-1", "question": "怎么下单", "answer": "点新建订单",
        "status": "success", "category": "operation_guide", "confidence": 0.85,
        "sources": '["order-task-create"]', "no_match_reason": None,
        "retrieval_trace": '{"dense": [["x", 0.6]]}', "feedback": None,
        "user_id": "u1", "conversation_id": "c1", "is_synthetic": 0,
        "created_at": datetime(2026, 12, 6, 10, 0, 0),
    }
    q, a = repo._row_to_question_answer(row)
    assert q.id == "rid-1" and q.sender_id == "u1"
    assert a.text == "点新建订单"
    assert a.sources == ["order-task-create"]
    assert a.status.value == "success"
    assert a.retrieval_trace == {"dense": [["x", 0.6]]}
    assert a.no_match_reason == ""


def test_row_mapping_bad_trace_is_safe():
    repo = MySQLQuestionRepository()
    row = {
        "record_id": "r", "question": "q", "answer": "a", "status": "no_match",
        "category": "general", "confidence": 0.0, "sources": None,
        "no_match_reason": "gap", "retrieval_trace": "not-json{{",
        "user_id": "u", "conversation_id": None,
        "created_at": "2026-12-06 10:00:00",
    }
    q, a = repo._row_to_question_answer(row)
    assert a.retrieval_trace == {}  # 坏 JSON 不抛错，退化为空 dict
    assert a.no_match_reason == "gap"


def test_save_daily_summary_is_noop():
    """MySQL 仓储不写 daily_summary（派生数据），方法应为安全空操作。"""
    repo = MySQLQuestionRepository()
    assert repo.save_daily_summary("2026-12-06", "general", 3, "[]") is None


@pytest.mark.parametrize("source,enabled,expected_fallback", [
    ("sqlite", False, True),
    ("mysql", False, True),   # mysql 但未启用 → 回退 sqlite
])
def test_create_question_repo_fallback(monkeypatch, source, enabled, expected_fallback):
    from src.config import settings
    from src.main import _create_question_repo
    from src.infrastructure.repositories.question_repo import SQLiteQuestionRepository
    from unittest.mock import MagicMock

    monkeypatch.setattr(settings, "QUESTION_SOURCE", source)
    monkeypatch.setattr(settings, "MYSQL_ENABLED", enabled)
    repo = _create_question_repo(MagicMock())
    assert isinstance(repo, SQLiteQuestionRepository) == expected_fallback

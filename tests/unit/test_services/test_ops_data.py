"""运营面板数据层（ops_data）单测：明细查询、指标快照、指标分组、访问守卫。

只测纯函数与可构造的临时库，不依赖在线服务。
"""

import sqlite3

import pytest

from src.services import ops_data
from src.shared.metrics import inc, observe, reset, set_gauge


def _mk_db(path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("""
        CREATE TABLE question_records (
            id TEXT PRIMARY KEY, question TEXT, answer TEXT, status TEXT, category TEXT,
            confidence REAL, feedback TEXT, feedback_reason TEXT, no_match_reason TEXT,
            sources TEXT, retrieval_trace TEXT, is_synthetic INTEGER DEFAULT 0,
            created_at TEXT
        )
    """)
    trace = '{"dense":[["a",0.9]],"prompt_cards":["a"],"grounding_unsupported":["X1"]}'
    rows = [
        ("1", "怎么下单", "进入订单页新建", "success", "operation_guide", 0.8,
         "resolved", None, None, '["订单 - 新建"]', trace,
         0, "2099-12-06T10:00:00"),
        ("2", "怎么退款", "暂无资料", "no_match", "general", 0.0,
         None, None, "gap", "[]", None, 0, "2099-12-06T11:00:00"),
        ("3", "seed", "x", "success", "general", 0.5,
         None, None, None, "[]", None, 1, "2099-12-06T12:00:00"),
    ]
    conn.executemany("INSERT INTO question_records VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


@pytest.fixture
def patched_db(tmp_path, monkeypatch):
    db = tmp_path / "a.db"
    _mk_db(db)
    monkeypatch.setattr(ops_data.settings, "ANALYTICS_DB_PATH", str(db))
    monkeypatch.setattr(ops_data.settings, "QUESTION_SOURCE", "sqlite")
    return db


def test_questions_filters_and_strips_synthetic(patched_db):
    data = ops_data.fetch_questions(days=365)
    assert data["available"] is True
    assert data["total"] == 2  # 合成数据被排除
    ids = [it["id"] for it in data["items"]]
    assert "3" not in ids


def test_questions_status_and_keyword(patched_db):
    data = ops_data.fetch_questions(days=365, status="no_match")
    assert data["total"] == 1
    assert data["items"][0]["no_match_label"].startswith("检索无结果")

    data = ops_data.fetch_questions(days=365, keyword="下单")
    assert data["total"] == 1


def test_question_detail_parses_trace(patched_db):
    d = ops_data.fetch_question_detail("1")
    assert d is not None
    assert d["sources"] == ["订单 - 新建"]
    assert d["trace"]["dense"][0]["card_id"] == "a"
    assert d["trace"]["prompt_cards"] == ["a"]
    assert d["trace"]["grounding_unsupported"] == ["X1"]


def test_question_detail_missing(patched_db):
    assert ops_data.fetch_question_detail("nope") is None


def test_metrics_snapshot_groups_and_p95(monkeypatch):
    reset()
    try:
        observe("sdt_qa_seconds", 2.0)
        observe("sdt_qa_seconds", 4.0)
        inc("sdt_qa_answers_total", {"status": "success"}, 3)
        inc("sdt_qa_no_match_total", {"reason": "gap"}, 1)
        set_gauge("sdt_index_cards", 245, {"provider": "local"})
        monkeypatch.setattr(ops_data.settings, "EMBEDDING_PROVIDER", "local")

        snap = ops_data.fetch_metrics_snapshot()
        assert snap["available"] is True
        assert snap["p95"]["qa"] > 0
        assert snap["index"]["cards"] == 245
        keys = {g["key"] for g in snap["groups"]}
        assert "qa" in keys
        qa_rows = next(g for g in snap["groups"] if g["key"] == "qa")["rows"]
        assert any("p95" == r["detail"] for r in qa_rows)
    finally:
        reset()


def test_sanitize_keyword():
    assert ops_data.sanitize_keyword("  ") is None
    assert ops_data.sanitize_keyword("a\x00b") == "ab"
    assert len(ops_data.sanitize_keyword("x" * 500)) == ops_data.MAX_KEYWORD_LEN


def test_write_guard_rejects_remote(monkeypatch):
    """非本机请求默认拒绝写操作。"""
    from fastapi import HTTPException
    from src.api.routes import ops as ops_route

    class _Client:
        host = "203.0.113.9"

    class _Req:
        client = _Client()

    monkeypatch.setattr(ops_route.settings, "OPS_ALLOW_REMOTE_WRITE", False)
    with pytest.raises(HTTPException) as ei:
        ops_route._require_write(_Req())
    assert ei.value.status_code == 403


def test_write_guard_allows_local():
    from src.api.routes import ops as ops_route

    class _Client:
        host = "127.0.0.1"

    class _Req:
        client = _Client()

    ops_route._require_write(_Req())  # 不抛异常即通过

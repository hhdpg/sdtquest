"""看板数据层测试：只读取数、路径锚定、Prometheus 解析、p95 估算。

不依赖任何 UI 框架，只验证面板背后的取数与解析逻辑。
"""

import sqlite3

import pytest

from src.services.dashboard_data import (
    _resolve_db_path,
    fetch_business_data,
    parse_prometheus_text,
    p95_from_histogram,
)

PA = pytest.mark.asyncio


def _mk_db(path) -> None:
    """建一个最小 question_records 表并塞几条数据。"""
    conn = sqlite3.connect(path)
    conn.execute("""
        CREATE TABLE question_records (
            id TEXT PRIMARY KEY, question TEXT, status TEXT, category TEXT,
            confidence REAL, feedback TEXT, no_match_reason TEXT,
            is_synthetic INTEGER DEFAULT 0, created_at TEXT
        )
    """)
    rows = [
        ("1", "怎么下单", "success", "operation_guide", 0.85, "resolved", None, 0, "2026-12-06 10:00:00"),
        ("2", "订单怎么创建", "success", "operation_guide", 0.8, None, None, 0, "2026-12-06 11:00:00"),
        ("3", "这是什么报错", "no_match", "general", 0.0, "useless", "gap", 0, "2026-12-06 12:00:00"),
        ("4", "seed 问", "success", "general", 0.5, None, None, 1, "2026-12-06 13:00:00"),
    ]
    conn.executemany(
        "INSERT INTO question_records VALUES (?,?,?,?,?,?,?,?,?)", rows
    )
    conn.commit()
    conn.close()


def test_resolve_db_path_anchors_to_project_root():
    """相对路径锚定到项目根，而非 cwd。"""
    p = _resolve_db_path("./data/analytics.db")
    assert p.is_absolute()
    assert p.name == "analytics.db"
    assert p.parent.name == "data"
    # 绝对路径原样返回
    abs_path = "/tmp/foo.db"
    assert str(_resolve_db_path(abs_path)) == abs_path


def test_fetch_business_data_counts_real_only(tmp_path):
    db = tmp_path / "a.db"
    _mk_db(db)
    data = fetch_business_data(days=30, db_path=str(db))
    assert data["available"] is True
    s = data["summary"]
    # 合成数据(is_synthetic=1)应被排除：真实 3 条
    assert s["total"] == 3
    assert s["success"] == 2
    assert s["no_match"] == 1
    assert s["feedback_count"] == 2
    assert s["satisfaction"] == pytest.approx(0.5)  # 1 resolved / 2 有反馈
    assert data["no_match_reason"] == {"gap": 1}
    assert data["by_day"][0]["day"] == "2026-12-06"


def test_fetch_business_data_missing_db_is_safe(tmp_path):
    data = fetch_business_data(days=7, db_path=str(tmp_path / "nope.db"))
    assert data["available"] is False
    assert data["summary"]["total"] == 0


def test_parse_prometheus_text():
    text = """
# HELP sdt_qa_total x
# TYPE sdt_qa_total counter
sdt_qa_answers_total{status="success"} 12
sdt_qa_answers_total{status="no_match"} 3
sdt_rerank_seconds_bucket{le=0.5} 10
sdt_rerank_seconds_bucket{le=+Inf} 12
sdt_rerank_seconds_count 12
sdt_rerank_seconds_sum 3.6
sdt_index_vectors{provider="local"} 838
"""
    samples = parse_prometheus_text(text)
    names = {s["name"] for s in samples}
    assert "sdt_qa_answers_total" in names
    assert "sdt_index_vectors" in names
    # 注释行被跳过
    assert all(not s["name"].startswith("#") for s in samples)


def test_p95_from_histogram_interpolates():
    hist = {
        "buckets": [
            {"le": "0.1", "count": 50},
            {"le": "0.5", "count": 90},
            {"le": "1.0", "count": 95},
            {"le": "+Inf", "count": 100},
        ],
        "count": 100,
    }
    # p95 恰好落在 1.0 桶边界
    assert p95_from_histogram(hist) == pytest.approx(1.0)


def test_p95_empty():
    assert p95_from_histogram({}) == 0.0


def test_parse_labels_accepts_unquoted_le():
    """Prometheus 的 le 桶边界不带引号（le=0.25 / le=+Inf），必须能解析。

    回归：旧解析器只认 k="v"，le 全被丢掉，直方图 p95 恒为 0。
    """
    from src.services.dashboard_data import _parse_labels

    assert _parse_labels('le=0.25')["le"] == "0.25"
    assert _parse_labels('le=+Inf')["le"] == "+Inf"
    assert _parse_labels('mode="on",le=0.5')["mode"] == "on"
    assert _parse_labels('mode="on",le=0.5')["le"] == "0.5"


def test_p95_from_real_prometheus_text():
    """端到端：真实文本 → 解析 → 分组 → p95 非零。"""
    text = (
        'sdt_qa_seconds_bucket{le=0.5} 2\n'
        'sdt_qa_seconds_bucket{le=1} 5\n'
        'sdt_qa_seconds_bucket{le=+Inf} 10\n'
        'sdt_qa_seconds_sum 7.5\n'
        'sdt_qa_seconds_count 10\n'
    )
    hist = {"buckets": []}
    for s in parse_prometheus_text(text):
        n = s["name"]
        if n.endswith("_bucket"):
            hist["buckets"].append({"le": s["labels"].get("le", ""), "count": s["value"]})
        elif n.endswith("_sum") or n.endswith("_count"):
            hist[n.rsplit("_", 1)[1]] = s["value"]
    assert p95_from_histogram(hist) > 0

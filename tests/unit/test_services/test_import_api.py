"""文档导入接口（/api/ops/import/*）与字段健康（#24 / #25）单测。

覆盖：
    · 解析 → 预览 → 生成草稿（origin=import）的完整 API 链路；
    · 非法 base64 / 不支持格式 / 会话过期 的明确错误；
    · 写入守卫（远程且未放行时 403）；
    · 字段健康报表口径与 question_patterns 参与规则打分。
"""

import base64

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.routes import ops as ops_route
from src.infrastructure.review_queue import ReviewQueue

_MD = """# 订单手册

## 一、新建订单

在订单管理页点击新建订单，填写收件人、寄件人、物品信息后提交，系统校验通过后生成运单号。

## 二、常见问题

为什么提示地址不规范？地址须包含省市区与街道门牌号，否则系统拒绝下单。
"""


@pytest.fixture
def client(tmp_path, monkeypatch):
    db = tmp_path / "rq.db"
    review_dir = tmp_path / "ingest"
    monkeypatch.setattr(ops_route.settings, "REVIEW_QUEUE_DB_PATH", str(db))
    monkeypatch.setattr(ops_route.settings, "DOC_INGEST_DIR", str(review_dir))
    monkeypatch.setattr(ops_route.settings, "DOC_INGEST_MAX_MB", 5)
    monkeypatch.setattr(ops_route.settings, "OPS_ALLOW_REMOTE_WRITE", True)
    app = FastAPI()
    app.include_router(ops_route.router, prefix="/api")
    return TestClient(app), db


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def test_parse_then_generate_drafts(client):
    tc, db = client
    res = tc.post("/api/ops/import/parse", json={
        "filename": "订单手册.md", "content_b64": _b64(_MD),
    }).json()
    assert res["ok"] is True
    assert res["sections"]
    assert all("preview" in s for s in res["sections"])
    indices = [s["index"] for s in res["sections"]]

    gen = tc.post("/api/ops/import/drafts", json={
        "upload_id": res["upload_id"], "indices": indices,
        "module": "订单", "owner": "01415465",
    }).json()
    assert gen["ok"] is True
    assert gen["created"] == len(indices)

    queue = ReviewQueue(db)
    pending = queue.list_pending()
    assert len(pending) == len(indices)
    assert all(d["origin"] == "import" for d in pending)


def test_import_fingerprint_ignores_same_section_across_files(client):
    """不同手册里同名章节（如「注意事项」）不应互相去重。"""
    tc, db = client
    md = (
        "## 注意事项\n\n"
        "操作前请确认账号已开通相应权限，否则按钮不可点击；"
        "同时需确认组织未停用、月结卡号有效，且当前账号属于该业务组织。"
    )
    for name in ("A 手册.md", "B 手册.md"):
        res = tc.post("/api/ops/import/parse", json={
            "filename": name, "content_b64": _b64(md),
        }).json()
        tc.post("/api/ops/import/drafts", json={
            "upload_id": res["upload_id"], "indices": [0], "module": "订单",
        })
    assert len(ReviewQueue(db).list_pending()) == 2


def test_parse_rejects_bad_base64(client):
    tc, _ = client
    res = tc.post("/api/ops/import/parse", json={
        "filename": "a.md", "content_b64": "!!!not-base64!!!",
    })
    assert res.status_code == 400
    assert "base64" in res.json()["detail"]


def test_parse_rejects_unsupported_ext(client):
    tc, _ = client
    res = tc.post("/api/ops/import/parse", json={
        "filename": "a.exe", "content_b64": _b64("x"),
    })
    assert res.status_code == 400
    assert "不支持" in res.json()["detail"]


def test_drafts_missing_session_404(client):
    tc, _ = client
    res = tc.post("/api/ops/import/drafts", json={
        "upload_id": "0123456789abcdef0123456789abcdef", "indices": [0],
    })
    assert res.status_code == 404


def test_drafts_empty_selection_400(client):
    tc, _ = client
    res = tc.post("/api/ops/import/parse", json={
        "filename": "a.md", "content_b64": _b64(_MD),
    }).json()
    res2 = tc.post("/api/ops/import/drafts", json={
        "upload_id": res["upload_id"], "indices": [999],
    })
    assert res2.status_code == 400


def test_import_requires_write_guard(tmp_path, monkeypatch):
    """远程来源且未放行写操作 → 403。"""
    monkeypatch.setattr(ops_route.settings, "OPS_ALLOW_REMOTE_WRITE", False)
    monkeypatch.setattr(ops_route.settings, "REVIEW_QUEUE_DB_PATH", str(tmp_path / "rq.db"))
    monkeypatch.setattr(ops_route.settings, "DOC_INGEST_DIR", str(tmp_path / "ingest"))
    app = FastAPI()
    app.include_router(ops_route.router, prefix="/api")
    res = TestClient(app).post("/api/ops/import/parse", json={
        "filename": "a.md", "content_b64": _b64(_MD),
    })
    assert res.status_code == 403


# ── 字段健康（#25）──────────────────────────────────
def _card(root, name, data):
    import yaml

    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


def test_field_health_reports_active_and_inactive(tmp_path):
    from src.services import ops_data

    root = tmp_path / "cards"
    _card(root, "a.yaml", {
        "card_id": "order-task-a", "type": "task", "title": "怎么下单",
        "one_liner": "进入订单页新建。", "body": "正文。" * 30,
        "anchors": ["下单"], "module": "订单", "source_ref": ["x#1"],
        "owner": "u", "verified_at": "2026-12-01",
        "question_patterns": ["如何下单"],
        "roles": ["客服"], "permissions": ["a:b:c"],
    })
    data = ops_data.fetch_field_health(root)
    assert data["available"] is True
    by_field = {f["field"]: f for f in data["fields"]}
    assert by_field["question_patterns"]["filled"] == 1
    assert by_field["question_patterns"]["active"] is True
    assert by_field["roles"]["active"] is False
    assert by_field["permissions"]["active"] is False


def test_orphan_cards_lists_thick_bodies(tmp_path):
    from src.services.card_validation import orphan_cards

    thick = {"card_id": "a", "body": "字" * 600}
    has_detail = {"card_id": "b", "body": "字" * 600, "detail": "详情"}
    rows = orphan_cards([(tmp_path / "a.yaml", thick), (tmp_path / "b.yaml", has_detail)])
    assert [r["card_id"] for r in rows] == ["a"]


# ── question_patterns 进规则打分（#25）──────────────
def test_question_patterns_affect_rule_score():
    from src.rag.card_scoring import CardScorer

    scorer = CardScorer.from_config().fit([])
    base = {
        "card_id": "x", "type": "task", "title": "新建订单",
        "one_liner": "进入订单页新建。",
        "body": "正文内容", "anchors": ["下单"],
        "module": "订单",
    }
    left = dict(base)
    right = dict(base, question_patterns=["怎样寄件"])

    s_base = scorer.score("怎样寄件", left)
    s_with = scorer.score("怎样寄件", right)
    assert s_with > s_base

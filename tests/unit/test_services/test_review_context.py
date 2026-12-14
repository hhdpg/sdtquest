"""审核页「老卡现状」上下文（ops_data._review_card_context）单测。

针对改动：审核队列原本只回 similar_card 裸 id，审核人看不到老卡答案，
无法判定 keep / replace / 新建。这里固定住补齐后的字段口径。
"""

import pytest
import yaml

from src.services import ops_data


def _write_card(root, filename, data):
    p = root / filename
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return p


@pytest.fixture
def cards_dir(tmp_path):
    root = tmp_path / "cards"
    _write_card(root, "order/order-task-query-waybill.yaml", {
        "card_id": "order-task-query-waybill", "type": "task",
        "title": "怎么查询运单？", "one_liner": "运单管理 → 运单列表查询。",
        "body": "老卡正文：填写条件后点查询，再导出。",
        "anchors": ["查询运单", "运单列表"],
        "question_patterns": ["运单怎么查"],
        "module": "订单", "source_ref": ["docs/order.md#5.2"],
        "owner": "01415465", "verified_at": "2026-11-24",
    })
    _write_card(root, "sdt/sdt-rule-data-security.yaml", {
        "card_id": "sdt-rule-data-security", "type": "rule",
        "title": "数据安全规则", "one_liner": "敏感信息按角色收敛。",
        "body": "正文" * 50, "anchors": ["数据安全", "权限"], "module": "顺店通",
        "source_ref": ["docs/security.md#1"], "owner": "x",
    })
    return root


def _draft(mode="amend", similar="order-task-query-waybill"):
    return {
        "draft_id": "draft-x",
        "question": "运单列表页怎么操作让员工看不了下单信息",
        "mode": mode,
        "similar_card": similar,
    }


def _base():
    return {
        "card_id": "order-task-query-waybill",
        "anchors": ["运单列表", "查询运单", "隐藏"],
        "question_patterns": ["运单怎么查", "怎么隐藏下单信息"],
    }


def test_amend_returns_old_card_and_new_terms(cards_dir):
    ctx = ops_data._review_card_context(_draft(), _base(), cards_dir)
    assert ctx["target"]["card_id"] == "order-task-query-waybill"
    assert ctx["target"]["one_liner"] == "运单管理 → 运单列表查询。"
    assert "填写条件后点查询" in ctx["target"]["body"]
    # 已有问法不再重复算进「新增」
    assert ctx["new_anchors"] == ["隐藏"]
    assert ctx["new_patterns"] == ["怎么隐藏下单信息"]
    assert ctx["warning"] == ""


def test_missing_old_card_gives_warning(cards_dir):
    ctx = ops_data._review_card_context(_draft(similar="nope-card"), _base(), cards_dir)
    assert ctx["target"] is None
    assert "找不到老卡" in ctx["warning"]


def test_similar_candidates_exclude_nothing_but_carry_score(cards_dir):
    ctx = ops_data._review_card_context(_draft(), _base(), cards_dir)
    ids = [s["card_id"] for s in ctx["similar"]]
    assert "order-task-query-waybill" in ids
    assert all("score" in s for s in ctx["similar"])


def test_new_mode_has_empty_context(cards_dir):
    ctx = ops_data._review_card_context(_draft(mode="new", similar=""), _base(), cards_dir)
    assert ctx == {"target": None, "similar": [], "new_anchors": [], "new_patterns": [], "warning": ""}


# ── 切换并入目标卡（fetch_card_context）────────────────
def test_card_context_switches_target_and_recomputes_diff(cards_dir, tmp_path, monkeypatch):
    """换到另一张老卡时，必须返回那张卡的内容，并按它的已有问法重算差集。"""
    from src.infrastructure.review_queue import ReviewQueue
    import yaml

    db = tmp_path / "rq.db"
    queue = ReviewQueue(db)
    queue.add(
        draft_id="draft-x", question="运单列表页怎么操作让员工看不了下单信息",
        yaml_content=yaml.safe_dump(_base(), allow_unicode=True, sort_keys=False),
        mode="amend", similar_card="order-task-query-waybill",
    )
    monkeypatch.setattr(ops_data.settings, "REVIEW_QUEUE_DB_PATH", str(db))

    ctx = ops_data.fetch_card_context(
        "sdt-rule-data-security", draft_id="draft-x", cards_dir=cards_dir,
    )
    assert ctx["target"]["card_id"] == "sdt-rule-data-security"
    assert ctx["target"]["title"] == "数据安全规则"
    # 该卡已有问法只有「数据安全」「权限」，草稿的三个锚点全是新增
    assert ctx["new_anchors"] == ["运单列表", "查询运单", "隐藏"]
    assert ctx["new_patterns"] == ["运单怎么查", "怎么隐藏下单信息"]


def test_card_context_unknown_card_warns(cards_dir):
    ctx = ops_data.fetch_card_context("no-such-card", cards_dir=cards_dir)
    assert ctx["target"] is None
    assert ctx["warning"]
    assert ctx["similar"] == []

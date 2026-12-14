"""审核接口的「并入目标 / 改为新建」定向逻辑单测。

覆盖改动点：
    · 审核人选「其实是另一件事」→ target_mode=new，草稿 mode 改回 new，
      并以新生成的 card_id 写盘（不能沿用草稿里的老卡 card_id 撞文件）；
    · 审核人在页面换并入目标 → merge_target 覆盖草稿原值。
"""

import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.routes import ops as ops_route
from src.infrastructure.review_queue import ReviewQueue
from src.services import card_form
from src.services.review_actions import ReviewActions


def _parse(draft):
    # parse 只读 yaml_content，不依赖库表
    return ReviewActions(ReviewQueue(":memory:")).parse(draft)


def _old_card(tmp_path):
    p = tmp_path / "data" / "cards" / "订单" / "order-task-query-waybill.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump({
        "card_id": "order-task-query-waybill", "type": "task", "title": "怎么查询运单？",
        "one_liner": "运单管理 → 运单列表查询。", "body": "老卡正文，填写条件后查询。",
        "anchors": ["查询运单"], "module": "订单", "source_ref": ["docs/o.md#1"],
        "owner": "x", "verified_at": "2026-11-24",
    }, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return p


def _skeleton():
    return {
        "card_id": "order-task-query-waybill", "type": "faq",
        "title": "运单列表页怎么操作让员工看不了下单信息",
        "one_liner": "【待补：一句话结论】", "body": "【待补：正文】",
        "anchors": ["运单列表", "隐藏"], "question_patterns": ["怎么隐藏下单信息"],
        "module": "订单", "related": ["order-task-query-waybill"],
    }


def _client(tmp_path, monkeypatch):
    db = tmp_path / "rq.db"
    q = ReviewQueue(db)
    q.add(
        draft_id="draft-x", question="运单列表页怎么操作让员工看不了下单信息",
        yaml_content=yaml.safe_dump(_skeleton(), allow_unicode=True, sort_keys=False),
        mode="amend", similar_card="order-task-query-waybill",
    )
    monkeypatch.setattr(ops_route.settings, "REVIEW_QUEUE_DB_PATH", str(db))
    monkeypatch.setattr(ops_route.settings, "OPS_ALLOW_REMOTE_WRITE", True)
    monkeypatch.setattr(ops_route, "_PROJECT_ROOT", tmp_path)

    app = FastAPI()
    app.include_router(ops_route.router, prefix="/api")
    return TestClient(app), q


def _form(draft):
    d = _parse(draft)
    f = card_form.card_to_form(d)
    f["_question"] = draft["question"]
    f["card_id"] = d["card_id"]
    f["title"] = "运单列表页怎么隐藏下单信息"
    f["one_liner"] = "运单列表页不展示下单信息需收窄角色数据权限。"
    f["body"] = "在运单列表页按角色收敛下单信息字段的可见范围，普通员工不展示下单明细。"
    return f


def test_approve_as_new_card_gets_fresh_id(tmp_path, monkeypatch):
    _old_card(tmp_path)
    client, queue = _client(tmp_path, monkeypatch)
    d = queue.get("draft-x")
    form = _form(d)

    res = client.post("/api/ops/review/draft-x", json={
        "action": "approve", "form": form, "target_mode": "new", "answer_mode": "keep",
    }).json()
    assert res["ok"], res
    written = list((tmp_path / "data" / "cards" / "订单").glob("*.yaml"))
    ids = {yaml.safe_load(p.read_text(encoding="utf-8"))["card_id"] for p in written}
    # 老卡未被覆盖，且新卡用了新 id
    assert "order-task-query-waybill" in ids
    assert len(ids) == 2
    assert queue.get("draft-x")["mode"] == "new"


def test_approve_merge_target_switches_old_card(tmp_path, monkeypatch):
    _old_card(tmp_path)
    other = tmp_path / "data" / "cards" / "订单" / "order-task-other.yaml"
    other.write_text(yaml.safe_dump({
        "card_id": "order-task-other", "type": "task", "title": "另一张卡",
        "one_liner": "另一张答案。", "body": "正文", "anchors": ["别的"],
        "module": "订单", "source_ref": ["docs/x#1"], "owner": "x",
    }, allow_unicode=True, sort_keys=False), encoding="utf-8")
    client, queue = _client(tmp_path, monkeypatch)
    d = queue.get("draft-x")

    res = client.post("/api/ops/review/draft-x", json={
        "action": "approve", "form": _form(d),
        "merge_target": "order-task-other", "answer_mode": "keep",
    }).json()
    assert res["ok"], res
    merged = yaml.safe_load(other.read_text(encoding="utf-8"))
    assert "隐藏" in merged["anchors"]
    assert queue.get("draft-x")["similar_card"] == "order-task-other"

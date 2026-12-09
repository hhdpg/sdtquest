"""补卡查重服务（CardLookup）单测。"""

from src.services.card_lookup import CardLookup


def _write_card(tmp_path, card_id, title, one_liner, anchors=None, module="订单"):
    import yaml
    p = tmp_path / f"{card_id}.yaml"
    p.write_text(yaml.safe_dump({
        "card_id": card_id, "type": "task", "title": title,
        "one_liner": one_liner, "body": "正文" * 150,
        "anchors": anchors or [title], "module": module,
        "source_ref": ["docs/x.md#1"], "owner": "x", "verified_at": "2026-12-09",
    }, allow_unicode=True), encoding="utf-8")


def test_empty_dir_returns_empty(tmp_path) -> None:
    assert CardLookup(tmp_path).find("怎么下单") == []


def test_finds_similar_card(tmp_path) -> None:
    _write_card(tmp_path, "order-task-create", "怎么下单？订单怎么创建", "进入订单页新建订单并提交。",
                anchors=["下单", "新建订单", "创建订单"])
    found = CardLookup(tmp_path).find("怎么新建订单")
    assert found
    assert found[0]["card_id"] == "order-task-create"
    assert "score" in found[0]


def test_returns_full_card_fields(tmp_path) -> None:
    """查重结果要带完整答案，审核人员据此判断老卡答案是否一致。"""
    _write_card(tmp_path, "order-task-create", "怎么下单", "进入订单页新建订单并提交。",
                anchors=["下单", "新建订单"])
    found = CardLookup(tmp_path).find("怎么下单")[0]
    assert found["one_liner"] == "进入订单页新建订单并提交。"
    assert found["body"]
    assert "下单" in found["anchors"]


def test_no_match_returns_empty(tmp_path) -> None:
    _write_card(tmp_path, "order-task-create", "怎么下单", "进入订单页新建订单。", anchors=["下单"])
    # 完全不相关的问题
    assert CardLookup(tmp_path).find("今天天气怎么样") == []


def test_top_k_limit(tmp_path) -> None:
    for i in range(5):
        _write_card(tmp_path, f"order-task-x{i}", f"下单问题{i}怎么下单", "新建订单流程。",
                    anchors=["下单", f"新建订单{i}"])
    found = CardLookup(tmp_path).find("怎么下单", top_k=2)
    assert len(found) <= 2


def test_best_returns_first(tmp_path) -> None:
    _write_card(tmp_path, "order-task-create", "怎么下单", "进入订单页新建订单。", anchors=["下单", "新建订单"])
    best = CardLookup(tmp_path).best("怎么下单")
    assert best is not None
    assert best["card_id"] == "order-task-create"


def test_reload_on_new_card(tmp_path) -> None:
    lk = CardLookup(tmp_path)
    assert lk.find("怎么下单") == []
    _write_card(tmp_path, "order-task-create", "怎么下单", "进入订单页新建订单。", anchors=["下单", "新建订单"])
    # 新增卡片后应能查到（签名变更触发重载）
    assert lk.find("怎么下单")

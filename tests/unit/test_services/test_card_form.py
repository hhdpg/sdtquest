"""卡片表单模型（card_form）单测：转换、自动生成、分档校验。"""

from src.services import card_form


def test_auto_anchors_from_question() -> None:
    a = card_form.auto_anchors("组织为什么置灰", "禁用置灰，一级组织")
    assert "组织为什么置灰" in a
    assert "禁用置灰" in a


def test_simple_form_to_card_minimal() -> None:
    form = {
        "kind": card_form.SIMPLE,
        "title": "组织禁用为什么置灰？",
        "one_liner": "一级组织不允许禁用。",
        "body": "该组织是一级组织，系统不允许禁用。",
        "_question": "我想停用组织但按钮置灰",
    }
    card = card_form.form_to_card(form)
    assert card["title"]
    assert card["one_liner"]
    assert card["anchors"]  # 自动生成
    assert card["type"] == "faq"
    # 空字段被清掉（不污染）
    assert "source_ref" not in card


def test_simple_card_passes_relaxed_validation() -> None:
    form = {
        "kind": card_form.SIMPLE,
        "title": "组织禁用为什么置灰？",
        "one_liner": "一级组织不允许禁用。",
        "body": "该组织是一级组织，系统不允许禁用。",
        "_question": "为何置灰",
    }
    assert card_form.validate_form(form) == []
    from src.services.card_validation import validate_draft
    assert validate_draft(card_form.form_to_card(form)) == []


def test_full_card_requires_source_and_body() -> None:
    form = {"kind": card_form.FULL, "title": "下单流程", "one_liner": "进入订单页下单。"}
    errs = card_form.validate_form(form)
    assert any("详细说明" in e for e in errs)
    assert any("来源" in e for e in errs)


def test_empty_form_reports_human_errors() -> None:
    errs = card_form.validate_form({"kind": card_form.SIMPLE, "title": "", "one_liner": ""})
    assert any("标题" in e for e in errs)
    assert any("一句话答案" in e for e in errs)


def test_placeholder_blocked() -> None:
    form = {"kind": card_form.SIMPLE, "title": "x", "one_liner": "【待补：结论】"}
    assert any("待补" in e for e in card_form.validate_form(form))


def test_amend_preserves_card_id_and_anchors() -> None:
    base = {"card_id": "order-task-create", "anchors": ["下单", "新建订单"], "module": "订单"}
    form = {
        "kind": card_form.SIMPLE, "title": "订单怎么创建", "one_liner": "进入订单页新建。",
        "body": "进入订单页点新建填写提交。", "_question": "新问题问法",
    }
    card = card_form.form_to_card(form, base_card=base)
    assert card["card_id"] == "order-task-create"
    assert "下单" in card["anchors"]  # 老锚点保留


def test_form_to_yaml_roundtrip() -> None:
    import yaml
    form = {"kind": card_form.SIMPLE, "title": "t", "one_liner": "一句话结论内容", "body": "正文内容"}
    text = card_form.form_to_yaml(form)
    data = yaml.safe_load(text)
    assert data["title"] == "t"
    assert data["one_liner"] == "一句话结论内容"


def test_card_to_form_infers_kind() -> None:
    long_body = "正文" * 150
    assert card_form.card_to_form({"body": long_body})["kind"] == card_form.FULL
    assert card_form.card_to_form({"body": "短正文"})["kind"] == card_form.SIMPLE


def test_guess_card_id_uses_module_prefix() -> None:
    cid = card_form.guess_card_id("组织为什么置灰", module="组织")
    assert cid.startswith("org-faq-")


def test_guess_card_id_uses_domain_hint_without_module() -> None:
    # module 没填，但问题含「订单」关键词 → order 前缀
    cid = card_form.guess_card_id("订单怎么查询运单", module="")
    assert cid.startswith("order-")


def test_guess_card_id_uses_english_hint() -> None:
    cid = card_form.guess_card_id("组织为什么置灰", module="组织", id_hint="qiwetongbu")
    assert cid == "org-faq-qiwetongbu"


def test_guess_card_id_format_valid() -> None:
    import re
    for q in ["纯中文问题测试", "POD是什么", "月结卡号未校验"]:
        cid = card_form.guess_card_id(q)
        assert re.match(r"^[a-z0-9]+-[a-z0-9-]+$", cid), cid


def test_form_to_card_uses_id_hint() -> None:
    card = card_form.form_to_card({
        "kind": card_form.SIMPLE, "title": "组织置灰", "one_liner": "企微不能禁用",
        "body": "x", "module": "组织", "card_id_hint": "qiwetongbu",
        "_question": "组织为什么置灰",
    })
    assert card["card_id"] == "org-faq-qiwetongbu"

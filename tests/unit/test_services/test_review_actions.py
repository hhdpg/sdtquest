"""ReviewActions（看板审核动作）单测。"""

import pytest
import yaml

from src.infrastructure.review_queue import ReviewQueue, fingerprint
from src.services.review_actions import ReviewActions

_VALID_CARD = {
    "card_id": "order-faq-tracking",
    "type": "faq",
    "title": "怎么查物流进度",
    "one_liner": "进入订单详情页即可查看物流节点与运单信息。",
    "body": (
        "在订单列表进入目标订单，点击物流按钮，可查看揽收、运输、派送、签收等"
        "全部物流节点与时间。运单号可在订单详情页复制，用于第三方或承运商官网"
        "查询具体的配送进度。"
    ),
    "anchors": ["查物流", "物流进度", "运单查询"],
    "question_patterns": ["怎么查物流", "快递到哪了", "运单号怎么查"],
    "module": "订单",
    "source_ref": ["united-store-be/order/logistics.md#3 查询"],
    "related": [],
    "owner": "01415465",
    "verified_at": "2026-12-09",
    "expires_at": "2027-06-09",
}


@pytest.fixture
def queue(tmp_path) -> ReviewQueue:
    return ReviewQueue(tmp_path / "rq.db")


@pytest.fixture
def actions(queue, tmp_path) -> ReviewActions:
    return ReviewActions(queue, cards_dir=tmp_path / "cards")


def _seed(queue: ReviewQueue, card: dict, mode: str = "new", similar: str = "") -> str:
    text = yaml.safe_dump(card, allow_unicode=True, sort_keys=False)
    q = card["title"]
    queue.add(
        draft_id=f"draft-{fingerprint(q)}",
        question=q,
        yaml_content=text,
        mode=mode,
        similar_card=similar,
    )
    return f"draft-{fingerprint(q)}"


def test_parse_strips_comments(actions) -> None:
    data = actions.parse({"yaml_content": "# 注释\ncard_id: x\ntype: faq"})
    assert data["card_id"] == "x"


def test_validate_text_ok(actions) -> None:
    text = yaml.safe_dump(_VALID_CARD, allow_unicode=True, sort_keys=False)
    assert actions.validate_text(text) == []


def test_validate_text_rejects_placeholder(actions) -> None:
    bad = dict(_VALID_CARD)
    bad["one_liner"] = "【待补：一句话结论】"
    text = yaml.safe_dump(bad, allow_unicode=True, sort_keys=False)
    errs = actions.validate_text(text)
    assert any("待补" in e for e in errs)


def test_validate_text_bad_yaml(actions) -> None:
    errs = actions.validate_text("card_id: [unclosed")
    assert errs and "YAML" in errs[0]


def test_approve_writes_card(actions, queue, tmp_path) -> None:
    did = _seed(queue, _VALID_CARD)
    ok, msg = actions.approve(did, reviewer="reviewer1")
    assert ok, msg
    written = tmp_path / "cards" / "订单" / "order-faq-tracking.yaml"
    assert written.exists()
    data = yaml.safe_load(written.read_text(encoding="utf-8"))
    assert data["card_id"] == "order-faq-tracking"
    # 状态变 approved
    assert queue.stats()["approved"] == 1


def test_approve_blocked_by_validation(actions, queue) -> None:
    bad = dict(_VALID_CARD)
    bad["one_liner"] = "【待补：一句话结论】"
    did = _seed(queue, bad)
    ok, msg = actions.approve(did, reviewer="r")
    assert not ok
    assert "校验" in msg
    assert queue.stats()["pending"] == 1


def test_approve_does_not_overwrite_existing(actions, queue, tmp_path) -> None:
    did = _seed(queue, _VALID_CARD)
    target = tmp_path / "cards" / "订单" / "order-faq-tracking.yaml"
    target.parent.mkdir(parents=True)
    target.write_text("card_id: existing", encoding="utf-8")

    ok, msg = actions.approve(did, reviewer="r")
    assert not ok
    assert "已存在" in msg
    assert target.read_text(encoding="utf-8") == "card_id: existing"


def test_approve_amend_keep_does_not_touch_answer(actions, queue, tmp_path) -> None:
    """默认 keep：只并问法，老卡答案正文不变。"""
    target = tmp_path / "cards" / "订单" / "order-task-create.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        yaml.safe_dump({
            "card_id": "order-task-create", "type": "task",
            "title": "怎么下单？", "one_liner": "旧答案一句话。",
            "body": "旧答案正文，这是业务事实。", "anchors": ["下单"],
            "module": "订单", "source_ref": ["docs/order.md#1"],
            "owner": "x", "verified_at": "2026-12-09",
        }, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    did = _seed(queue, _VALID_CARD, mode="amend", similar="order-task-create")
    ok, msg = actions.approve(did, reviewer="r", answer_mode="keep")
    assert ok, msg
    merged = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert "查物流" in merged["anchors"]           # 问法并入
    assert merged["one_liner"] == "旧答案一句话。"    # 答案不动
    assert merged["body"] == "旧答案正文，这是业务事实。"


def test_approve_amend_replace_updates_answer(actions, queue, tmp_path) -> None:
    """replace：用新答案替换老卡答案，同时并问法。"""
    target = tmp_path / "cards" / "订单" / "order-task-create.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        yaml.safe_dump({
            "card_id": "order-task-create", "type": "task",
            "title": "怎么下单？", "one_liner": "旧答案一句话。",
            "body": "旧答案正文。", "anchors": ["下单"],
            "module": "订单", "source_ref": ["docs/order.md#1"],
            "owner": "x", "verified_at": "2026-12-09",
        }, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    did = _seed(queue, _VALID_CARD, mode="amend", similar="order-task-create")
    ok, msg = actions.approve(did, reviewer="r", answer_mode="replace")
    assert ok, msg
    merged = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert merged["one_liner"] == _VALID_CARD["one_liner"]   # 新答案替换
    assert merged["body"] == _VALID_CARD["body"]
    assert "查物流" in merged["anchors"]


def test_approve_amend_keep_allows_placeholder_answers(actions, queue, tmp_path) -> None:
    """只并入问法时，答案字段还是【待补】占位符也应通过（答案不会被采用）。"""
    target = tmp_path / "cards" / "订单" / "order-task-create.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        yaml.safe_dump({
            "card_id": "order-task-create", "type": "task", "title": "怎么下单？",
            "one_liner": "老卡一句话。", "body": "老卡正文业务事实。",
            "anchors": ["下单"], "module": "订单",
            "source_ref": ["docs/order.md#1"], "owner": "x", "verified_at": "2026-12-09",
        }, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    # 草稿答案全是占位符，只有问法
    skeleton = {
        "card_id": "order-task-scatter-order", "type": "faq",
        "title": "如何新建订单",
        "one_liner": "【待补：一句话结论】",
        "body": "【待补：业务事实正文】",
        "anchors": ["如何新建订单", "怎么建单"],
        "module": "订单",
    }
    did = _seed(queue, skeleton, mode="amend", similar="order-task-create")
    ok, msg = actions.approve(did, reviewer="r", answer_mode="keep")
    assert ok, msg  # 不应因占位符被拦
    merged = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert "如何新建订单" in merged["anchors"]         # 问法并入
    assert merged["one_liner"] == "老卡一句话。"        # 老卡答案保留


def test_approve_amend_keep_requires_terms(actions, queue, tmp_path) -> None:
    """只并入问法且没有任何问法 → 应拦（并入等于空操作）。"""
    target = tmp_path / "cards" / "订单" / "order-task-create.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump({
        "card_id": "order-task-create", "type": "task", "title": "t",
        "one_liner": "老卡一句话内容。", "body": "老卡正文内容在这里说明。",
        "anchors": ["下单"], "module": "订单", "source_ref": ["docs/x.md#1"],
        "owner": "x", "verified_at": "2026-12-09",
    }, allow_unicode=True, sort_keys=False), encoding="utf-8")
    skeleton = {
        "card_id": "x", "type": "faq", "title": "问题",
        "one_liner": "【待补】", "body": "【待补】",
        "anchors": [], "question_patterns": [], "module": "订单",
    }
    did = _seed(queue, skeleton, mode="amend", similar="order-task-create")
    ok, msg = actions.approve(did, reviewer="r", answer_mode="keep")
    assert not ok
    assert "问法" in msg


def test_approve_amend_fallback_when_target_missing(actions, queue, tmp_path) -> None:
    # 目标老卡不存在 → 回退建议文件，不报错
    did = _seed(queue, _VALID_CARD, mode="amend", similar="order-task-create")
    ok, msg = actions.approve(did, reviewer="r")
    assert ok, msg
    patch = tmp_path / "cards" / "_amend" / "order-task-create.suggest.yaml"
    assert patch.exists()


def test_reject_marks_handled(actions, queue) -> None:
    did = _seed(queue, _VALID_CARD)
    assert actions.reject(did, reviewer="r", reason="重复") is True
    assert queue.is_handled(_VALID_CARD["title"]) is True


def test_approve_twice_blocked(actions, queue) -> None:
    did = _seed(queue, _VALID_CARD)
    ok1, _ = actions.approve(did, reviewer="r")
    ok2, msg = actions.approve(did, reviewer="r")
    assert ok1 is True
    assert ok2 is False
    assert "不可重复" in msg


def test_safe_segment_prevents_traversal() -> None:
    assert "../etc" not in ReviewActions._safe_segment("../etc/passwd")
    assert "/" not in ReviewActions._safe_segment("a/b")


def test_undefined_module_goes_to_drafts(actions, queue, tmp_path) -> None:
    """module 为「待定」时不应生成 data/cards/待定/ 脏目录，改收进 _drafts/。"""
    card = dict(_VALID_CARD)
    card["module"] = "待定"
    card["card_id"] = "faq-draft-abc"
    did = _seed(queue, card)
    ok, msg = actions.approve(did, reviewer="r")
    assert ok, msg
    written = tmp_path / "cards" / "_drafts" / "faq-draft-abc.yaml"
    assert written.exists()
    assert not (tmp_path / "cards" / "待定").exists()
    assert "_drafts" in msg


# ── 评测样本闭环（#27）────────────────────────────────
def _seed_feedback(queue, record_id: str, question: str = "怎么查物流") -> str:
    q = question
    did = f"draft-{fingerprint(q)}"
    queue.add(
        draft_id=did, question=q,
        yaml_content=yaml.safe_dump(_VALID_CARD, allow_unicode=True, sort_keys=False),
        mode="new", origin="feedback", record_id=record_id,
    )
    return did


def test_approve_new_backfills_gold(actions, queue) -> None:
    from src.services.eval_cases import FeedbackEvalStore

    store = FeedbackEvalStore(queue.db_path)
    store.capture(record_id="rec-1", question="怎么查物流", feedback="useless")
    did = _seed_feedback(queue, "rec-1")
    ok, msg = actions.approve(did, reviewer="r")
    assert ok, msg
    row = store.get_by_record("rec-1")
    assert row["status"] == "labeled"
    assert row["gold_card"] == "order-faq-tracking"


def test_approve_amend_backfills_target(actions, queue, tmp_path) -> None:
    from src.services.eval_cases import FeedbackEvalStore

    target = tmp_path / "cards" / "订单" / "order-task-create.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump({
        "card_id": "order-task-create", "type": "task", "title": "怎么下单？",
        "one_liner": "老卡一句话内容。", "body": "老卡正文内容在这里说明。",
        "anchors": ["下单"], "module": "订单", "source_ref": ["docs/x.md#1"],
        "owner": "x", "verified_at": "2026-12-09",
    }, allow_unicode=True, sort_keys=False), encoding="utf-8")

    store = FeedbackEvalStore(queue.db_path)
    store.capture(record_id="rec-2", question="怎么查物流", feedback="useless")
    did = _seed_feedback(queue, "rec-2")
    queue.set_mode(did, "amend", "order-task-create")
    ok, msg = actions.approve(did, reviewer="r", answer_mode="keep")
    assert ok, msg
    assert store.get_by_record("rec-2")["gold_card"] == "order-task-create"


def test_reject_excludes_eval_case(actions, queue) -> None:
    from src.services.eval_cases import FeedbackEvalStore

    store = FeedbackEvalStore(queue.db_path)
    store.capture(record_id="rec-3", question="怎么查物流", feedback="useless")
    did = _seed_feedback(queue, "rec-3")
    assert actions.reject(did, reviewer="r", reason="不该有卡")
    row = store.get_by_record("rec-3")
    assert row["status"] == "excluded"
    assert row["reason"] == "不该有卡"


def test_no_record_id_does_not_touch_eval_store(actions, queue) -> None:
    """夜跑 gap 草稿没有 record_id，审核不应影响评测样本（库里本就没有）。"""
    from src.services.eval_cases import FeedbackEvalStore

    store = FeedbackEvalStore(queue.db_path)
    did = _seed(queue, _VALID_CARD)  # 无 record_id
    ok, _ = actions.approve(did, reviewer="r")
    assert ok
    assert store.stats()["total"] == 0

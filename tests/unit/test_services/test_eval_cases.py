"""反馈评测样本（src.services.eval_cases）单测。

覆盖 #27 的闭环约定：
    · 负反馈 → needs_gold；正反馈有 trace 首卡 → 直接 labeled；
    · 草稿通过回填 gold / 被拒标记 excluded，终态不被重复 capture 降级；
    · 失效 gold（卡已删）由 eval_real 侧跳过（此处只测 store 口径）。
"""

import pytest

from src.services.eval_cases import (
    STATUS_EXCLUDED,
    STATUS_LABELED,
    STATUS_NEEDS_GOLD,
    FeedbackEvalStore,
)


@pytest.fixture
def store(tmp_path) -> FeedbackEvalStore:
    return FeedbackEvalStore(tmp_path / "rq.db")


def test_negative_feedback_needs_gold(store):
    row = store.capture(
        record_id="rec-1", question="怎么停用组织", answer="暂无资料",
        feedback="useless", reason="内容不完整",
    )
    assert row["status"] == STATUS_NEEDS_GOLD
    assert row["label"] == "negative"
    assert row["gold_card"] == ""
    assert store.stats()["needs_gold"] == 1


def test_positive_with_prompt_card_is_labeled(store):
    row = store.capture(
        record_id="rec-2", question="怎么下单", answer="进入订单页新建",
        feedback="resolved", prompt_cards=["order-task-create", "order-other"],
    )
    assert row["status"] == STATUS_LABELED
    assert row["gold_card"] == "order-task-create"


def test_positive_without_card_stays_needs_gold(store):
    row = store.capture(
        record_id="rec-3", question="什么情况", answer="...",
        feedback="resolved", prompt_cards=[],
    )
    assert row["status"] == STATUS_NEEDS_GOLD


def test_capture_is_idempotent_by_record(store):
    store.capture(record_id="rec-1", question="q", feedback="useless")
    store.capture(record_id="rec-1", question="q2", feedback="useless", reason="答非所问")
    cases = store.list_cases()
    assert len(cases) == 1
    assert cases[0]["question"] == "q2"
    assert cases[0]["reason"] == "答非所问"


def test_labeled_not_downgraded_by_capture(store):
    store.capture(
        record_id="rec-1", question="q", feedback="resolved",
        prompt_cards=["card-a"],
    )
    store.capture(record_id="rec-1", question="q", feedback="useless")
    row = store.get_by_record("rec-1")
    assert row["status"] == STATUS_LABELED
    assert row["gold_card"] == "card-a"


def test_assign_gold_promotes_needs_gold(store):
    store.capture(record_id="rec-1", question="q", feedback="useless")
    assert store.assign_gold("rec-1", "order-task-create", reviewer="u1")
    row = store.get_by_record("rec-1")
    assert row["status"] == STATUS_LABELED
    assert row["gold_card"] == "order-task-create"
    assert row["reviewer"] == "u1"


def test_assign_gold_skips_excluded(store):
    store.capture(record_id="rec-1", question="q", feedback="useless")
    store.exclude("rec-1", reason="判定不该有卡")
    assert not store.assign_gold("rec-1", "card-a")
    assert store.get_by_record("rec-1")["status"] == STATUS_EXCLUDED


def test_exclude_removes_from_labeled(store):
    store.capture(
        record_id="rec-1", question="q", feedback="resolved", prompt_cards=["card-a"],
    )
    store.exclude("rec-1", reason="gold 不准")
    assert store.load_labeled() == []
    assert store.stats()[STATUS_EXCLUDED] == 1


def test_load_labeled_only_returns_with_gold(store):
    store.capture(record_id="rec-1", question="q1", feedback="useless")
    store.capture(
        record_id="rec-2", question="q2", feedback="resolved", prompt_cards=["card-b"],
    )
    labeled = store.load_labeled()
    assert labeled == [{"question": "q2", "gold_card": "card-b", "label": "positive"}]


def test_same_file_as_review_queue(tmp_path):
    """与 ReviewQueue 同库文件时两张表共存、互不干扰。"""
    from src.infrastructure.review_queue import ReviewQueue

    db = tmp_path / "rq.db"
    queue = ReviewQueue(db)
    queue.add(draft_id="draft-x", question="怎么下单", yaml_content="card_id: x")
    store = FeedbackEvalStore(db)
    store.capture(record_id="rec-1", question="怎么下单", feedback="useless")
    assert len(queue.list_pending()) == 1
    assert len(store.list_cases()) == 1

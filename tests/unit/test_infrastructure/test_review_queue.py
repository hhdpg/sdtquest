"""ReviewQueue 草稿队列单测。"""

import pytest

from src.infrastructure.review_queue import ReviewQueue, fingerprint


@pytest.fixture
def queue(tmp_path) -> ReviewQueue:
    return ReviewQueue(tmp_path / "rq.db")


def _add(queue: ReviewQueue, question: str, **kw) -> bool:
    return queue.add(
        draft_id=kw.pop("draft_id", f"draft-{fingerprint(question)}"),
        question=question,
        yaml_content=kw.pop("yaml_content", "card_id: x"),
        **kw,
    )


def test_fingerprint_normalizes_punctuation() -> None:
    assert fingerprint("怎么下单？") == fingerprint("怎么下单")
    assert fingerprint("怎么 下单") == fingerprint("怎么下单")


def test_add_and_list_pending(queue) -> None:
    assert _add(queue, "怎么查物流", count=5) is True
    pending = queue.list_pending()
    assert len(pending) == 1
    assert pending[0]["question"] == "怎么查物流"


def test_duplicate_fingerprint_skipped(queue) -> None:
    assert _add(queue, "怎么查物流") is True
    # 同一问题（含问号差异）不应重复插入
    assert _add(queue, "怎么查物流？") is False
    assert len(queue.list_pending()) == 1


def test_ordered_by_count(queue) -> None:
    _add(queue, "低频问题", count=1)
    _add(queue, "高频问题", count=9)
    pending = queue.list_pending()
    assert pending[0]["question"] == "高频问题"


def test_set_status_and_handled(queue) -> None:
    _add(queue, "怎么查物流")
    d = queue.list_pending()[0]
    assert queue.is_handled("怎么查物流") is False

    assert queue.set_status(d["draft_id"], "rejected", reviewer="t", reject_reason="重复") is True
    assert queue.is_handled("怎么查物流") is True
    assert queue.list_pending() == []
    assert queue.stats()["rejected"] == 1


def test_pending_not_treated_as_handled(queue) -> None:
    """待审（pending）不算已处理，否则补卡队列永远只生成一次、后续无法更新。"""
    _add(queue, "怎么查物流")
    assert queue.is_handled("怎么查物流") is False


def test_update_yaml_only_pending(queue) -> None:
    _add(queue, "怎么查物流")
    d = queue.list_pending()[0]
    assert queue.update_yaml(d["draft_id"], "card_id: new") is True
    queue.set_status(d["draft_id"], "approved")
    # 已通过后不允许再改
    assert queue.update_yaml(d["draft_id"], "card_id: worse") is False


def test_get_missing_returns_none(queue) -> None:
    assert queue.get("nope") is None

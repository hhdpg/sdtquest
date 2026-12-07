"""真实问答评测集的结构校验。

评测集本身错了，门禁就失去意义。这里守住三条：
    1. gold 卡必须存在于 data/cards（否则永远召不回，指标失真）；
    2. 可答样本必须有 gold_card，不可答样本不得有 gold_card；
    3. 问题文本去重，避免重复样本放大某个指标。
"""

from pathlib import Path

import pytest

from scripts.real_cases import (
    REAL_CASES,
    answerable_cases,
    partial_cases,
    unanswerable_cases,
)


def _card_ids() -> set[str]:
    """从卡片目录读取全部 card_id。"""
    ids: set[str] = set()
    for p in Path("data/cards").rglob("*.yaml"):
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.startswith("card_id:"):
                ids.add(line.split(":", 1)[1].strip().strip('"').strip("'"))
                break
    return ids


def test_gold_cards_exist():
    ids = _card_ids()
    missing = [c.gold_card for c in answerable_cases() if c.gold_card not in ids]
    assert not missing, f"gold 卡不存在于 data/cards: {missing}"


def test_answerable_have_gold():
    for c in answerable_cases():
        assert c.gold_card, f"可答样本缺 gold_card: {c.question}"


def test_unanswerable_have_no_gold():
    for c in unanswerable_cases() + partial_cases():
        assert not c.gold_card, f"不可答样本不应有 gold_card: {c.question}"


def test_questions_unique():
    texts = [c.question for c in REAL_CASES]
    dup = {t for t in texts if texts.count(t) > 1}
    assert not dup, f"评测集存在重复问题: {dup}"


def test_eval_sets_cover_all_cases():
    total = len(REAL_CASES)
    covered = len(answerable_cases()) + len(unanswerable_cases()) + len(partial_cases())
    assert covered == total, "有样本未被任何评测集合覆盖（检查 partial 标记）"


@pytest.mark.parametrize("case", answerable_cases(), ids=lambda c: c.question[:20])
def test_answerable_case_shape(case):
    assert case.answerable is True
    assert case.partial is False

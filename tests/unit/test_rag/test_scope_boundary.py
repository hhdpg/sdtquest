"""规则11 scope.not_applies 显式边界单测（契约价误确认修复）。"""

from pathlib import Path

from src.rag.card_scoring import CardScorer, card_to_dict
from src.rag.card_loader import load_cards


def _scorer() -> CardScorer:
    cards = [card_to_dict(c) for c in load_cards(Path("data/cards"))]
    s = CardScorer.from_config()
    s.fit(cards)
    return s, cards


def test_not_applies_zeroes_rule_score():
    s, cards = _scorer()
    by_id = {c["card_id"]: c for c in cards}
    q = "契约价和标准价有什么区别"
    for cid in ("perf-task-system-mode", "sdt-glossary-pricing-edition", "order-glossary-order-types"):
        assert s.score(q, by_id[cid]) == 0.0, cid


def test_unrelated_question_not_zeroed_by_not_applies():
    """未命中 not_applies 的问题不为 0（避免误杀正常问答）。"""
    s, cards = _scorer()
    by_id = {c["card_id"]: c for c in cards}
    assert s.score("极速模式和标准模式有什么区别", by_id["perf-task-system-mode"]) > 0


def test_scope_hits_not_applies_helper():
    scope = {"applies": ["x"], "not_applies": ["契约价和标准价", "契约价（含说明）"]}
    assert CardScorer._hits_not_applies("契约价和标准价有什么区别？", scope) is True
    assert CardScorer._hits_not_applies("契约价怎么定", {"applies": [], "not_applies": ["契约价（含说明）"]}) is True
    assert CardScorer._hits_not_applies("怎么下单", scope) is False
    assert CardScorer._hits_not_applies("这是啥", {}) is False

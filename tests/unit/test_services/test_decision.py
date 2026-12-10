"""decision 模块单测（从 QAService 抽出的判定纯函数）。"""

from unittest.mock import MagicMock

from src.domain.enums import QuestionCategory
from src.rag.pipeline import RAGResult
from src.services.decision import (
    calculate_confidence,
    is_low_relevance,
    is_refusal,
    safe_float,
)


def _doc(**kw):
    d = MagicMock()
    d.relevance_source = kw.get("source", "")
    d.relevance = kw.get("relevance", 0.0)
    d.dense_similarity = kw.get("dense", 0.0)
    d.rerank_score = kw.get("rerank", 0.0)
    return d


def _rag(docs, sources=None):
    return RAGResult(
        question=MagicMock(), prompt="p", documents=docs,
        sources=sources if sources is not None else ["s"],
        category=QuestionCategory.GENERAL,
    )


class TestIsRefusal:
    def test_marker(self):
        assert is_refusal("这个问题我暂时没有资料") is True
        assert is_refusal("这个问题我暂时没有资料。") is True

    def test_not_refusal(self):
        assert is_refusal("在「订单管理 → 订单管理」可查看下单人字段。") is False
        assert is_refusal("") is False

    def test_long_text_not_refusal(self):
        # 长答案里引用「没有资料」不算拒答
        assert is_refusal("没有相关资料，" + "细节" * 40) is False


class TestIsLowRelevance:
    def test_empty_docs(self):
        assert is_low_relevance(_rag([]), 0.5) is True

    def test_rule_confirmed(self):
        assert is_low_relevance(_rag([_doc(source="rule")]), 0.5) is False

    def test_dense_above_threshold(self):
        assert is_low_relevance(_rag([_doc(source="dense", dense=0.6)]), 0.5) is False

    def test_dense_below_threshold(self):
        assert is_low_relevance(_rag([_doc(dense=0.3)]), 0.5) is True


class TestConfidence:
    def test_zero_docs(self):
        assert calculate_confidence(_rag([]), None, 0.5) == 0.0

    def test_rule_higher_than_dense(self):
        rule = _rag([_doc(source="rule")])
        dense = _rag([_doc(source="dense", dense=0.55)])
        assert calculate_confidence(rule, None, 0.5) > calculate_confidence(dense, None, 0.5)

    def test_category_caps(self):
        rag = _rag([_doc(source="rule")])
        assert calculate_confidence(rag, QuestionCategory.OPERATION_GUIDE, 0.5) <= 0.90
        assert calculate_confidence(rag, QuestionCategory.ANOMALY_TROUBLESHOOT, 0.5) <= 0.85


def test_safe_float_handles_mock():
    assert safe_float(MagicMock()) == 0.0 or isinstance(safe_float(MagicMock()), float)
    assert safe_float("0.5") == 0.5
    assert safe_float(None) == 0.0

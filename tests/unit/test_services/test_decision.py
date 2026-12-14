"""decision 模块单测（从 QAService 抽出的判定纯函数）。"""

from unittest.mock import MagicMock

from src.domain.enums import QuestionCategory
from src.rag.pipeline import RAGResult
from src.services.decision import (
    REFUSAL_FLAG,
    calculate_confidence,
    is_low_relevance,
    is_refusal,
    safe_float,
    strip_refusal_flag,
    verdict_refusal,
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

    def test_refusal_then_guidance_is_refusal(self):
        """首句就是拒答、后面补了一句指路 → 仍是拒答（真实链路实测场景）。"""
        text = (
            "这个问题我暂时没有资料。知识库中未包含您公司具体的月结卡号信息，"
            "无法直接告知具体号码，请查阅内部商务合同或联系运营人员获取。"
        )
        assert len(text) > 60
        assert is_refusal(text) is True

    def test_long_answer_with_marker_in_middle_not_refusal(self):
        """长回答中段顺带提到标记词、首句不是拒答 → 不算拒答。"""
        text = (
            "先在「订单管理 → 新建订单」里填写收寄件人与物品信息。"
            + "没有相关资料时请联系管理员。" * 5
        )
        assert is_refusal(text) is False


class TestRefusalFlag:
    def test_strip_flag(self):
        text, flagged = strip_refusal_flag("这个问题我暂时没有资料。[[NOKB]]")
        assert flagged is True
        assert REFUSAL_FLAG not in text
        assert text == "这个问题我暂时没有资料。"

    def test_no_flag_returns_original(self):
        text, flagged = strip_refusal_flag("正常答案")
        assert flagged is False and text == "正常答案"

    def test_verdict_flag_wins_over_length(self):
        """带标记、但答案超过旧 60 字话术上限的「没资料 + 指路」仍判拒答。"""
        answer = (
            "这个问题我暂时没有资料，但你可以去订单管理里看看，"
            "或者补充一下具体页面和操作步骤，比如在哪个菜单点的什么按钮、"
            "看到什么提示，我再帮你查。"
        )
        assert len(answer) > 60
        v = verdict_refusal(answer + REFUSAL_FLAG)
        assert v.is_refusal is True
        assert REFUSAL_FLAG not in v.text

    def test_flag_on_long_answered_text_is_not_refusal(self):
        """长答案末尾顺手带的标记不算拒答（已正常作答，不能被沉底）。"""
        answered = (
            "进「订单管理 → 新建订单」，填写寄件人、收件人和物品信息后点「下单」。\n"
            "1. 必填项：寄件人、收件人、物品信息（按系统提示逐项录入）\n"
            "2. 操作动作：核对信息无误后点击「下单」按钮完成创建\n"
            "3. 资料中未提到其他前置条件或数量上限，请以实际页面为准\n"
        )
        assert len(answered.strip()) > 80
        v = verdict_refusal(answered + REFUSAL_FLAG)
        assert v.is_refusal is False
        assert REFUSAL_FLAG not in v.text

    def test_verdict_flag_short_other_wording_is_refusal(self):
        """短答案 + 标记即拒答，不要求命中固定话术（模型可信自己的判定）。"""
        v = verdict_refusal("无法回答这个问题。[[NOKB]]")
        assert v.is_refusal is True
        assert REFUSAL_FLAG not in v.text

    def test_verdict_marker_fallback(self):
        """模型漏标记时仍按话术兜底识别。"""
        v = verdict_refusal("这个问题我暂时没有资料")
        assert v.is_refusal is True

    def test_verdict_normal_answer(self):
        v = verdict_refusal("在「订单管理 → 订单列表」里查看。")
        assert v.is_refusal is False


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

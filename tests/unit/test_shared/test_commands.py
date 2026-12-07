"""群内指令识别表单测。

覆盖: 归一化、反馈指令（含修饰/长句排除）、值班登记（需 @ 人）、
图片指代、澄清判断、负面反馈判定。
"""

import pytest

from src.shared.commands import (
    CHIT_CHAT_PHRASES,
    COMMANDS,
    clarify_missing_context,
    is_negative_feedback,
    match_command,
    normalize,
    refers_to_image,
)


class TestNormalize:
    def test_strips_punctuation_and_space(self):
        assert normalize(" 已解决，谢谢！ ") == "已解决谢谢"

    def test_empty(self):
        assert normalize("") == ""
        assert normalize("，，。") == ""


class TestFeedbackCommand:
    @pytest.mark.parametrize("text", [
        "已解决", "没用", "已解决，谢谢", "解决了!", "没用啊", "不好用", "没有用", "没啥用",
    ])
    def test_matches_feedback(self, text):
        spec = match_command(text)
        assert spec is not None and spec.name == "feedback"

    @pytest.mark.parametrize("text", [
        "这个问题解决了吗", "怎么下单", "之前那个问题还是没有解决怎么办", "值班室在哪",
    ])
    def test_rejects_long_or_normal(self, text):
        spec = match_command(text)
        assert spec is None or spec.name != "feedback"


class TestDutyRegistration:
    def test_requires_at_user(self):
        assert match_command("本周值班 @张三", at_users=[{"staff_id": "s1"}]) is not None
        assert match_command("本周值班 @张三", at_users=[{"staff_id": ""}]) is None
        assert match_command("本周值班", at_users=[{"staff_id": "s1"}]) is not None

    def test_plain_question_not_registration(self):
        spec = match_command("值班室在哪", at_users=[])
        assert spec is None


class TestRefersToImage:
    @pytest.mark.parametrize("text", ["图片里报的什么", "截图看一下", "图中是什么", "上面那张"])
    def test_true(self, text):
        assert refers_to_image(text)

    def test_false(self):
        assert not refers_to_image("怎么下单")


class TestClarify:
    @pytest.mark.parametrize("text", [
        "图片中报的什么问题", "这是什么报错", "帮忙看下这是什么情况", "你确定？",
    ])
    def test_needs_clarification(self, text):
        assert clarify_missing_context(text)

    @pytest.mark.parametrize("text", [
        "怎么下单", "接口下单报月结卡号未校验通过什么原因", "新建运单需要配置些什么", "",
    ])
    def test_no_clarification(self, text):
        assert clarify_missing_context(text) == ""


class TestNegativeFeedback:
    @pytest.mark.parametrize("text", ["没用", "没有用", "未解决", "答非所问", "不好用"])
    def test_negative(self, text):
        assert is_negative_feedback(text)

    @pytest.mark.parametrize("text", ["已解决", "有用", "解决了"])
    def test_positive(self, text):
        assert not is_negative_feedback(text)


def test_command_names_unique():
    names = [spec.name for spec in COMMANDS]
    assert len(names) == len(set(names))


def test_chit_chat_stored_without_trailing_punct():
    """澄清判定对尾部标点不敏感，词表本身应存裸短语。"""
    for phrase in CHIT_CHAT_PHRASES:
        assert phrase == phrase.rstrip("？?。.")

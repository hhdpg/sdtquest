"""formatting 模块单测（从 BotHandler 抽出的纯函数）。"""

from src.bot.formatting import (
    beautify_answer_markdown,
    clean_answer_text,
    extract_question,
)


class TestExtractQuestion:
    def test_single_at(self):
        assert extract_question("@机器人 如何创建订单?") == "如何创建订单?"

    def test_multiple_at(self):
        assert extract_question("@张三 @机器人 怎么操作?") == "怎么操作?"

    def test_no_at(self):
        assert extract_question("如何创建订单?") == "如何创建订单?"

    def test_whitespace_normalized(self):
        assert extract_question("  @机器人   如何  创建  订单?  ") == "如何 创建 订单?"

    def test_empty(self):
        assert extract_question("") == ""

    def test_only_at(self):
        assert extract_question("@机器人") == ""

    def test_at_without_space_before_body(self):
        # 已知限制：@ 后紧跟正文且无空格时，会把正文一起剥掉。
        # 记录现状，避免以后改动无意改变行为（源头是钉钉消息格式）。
        assert extract_question("@机器人怎么下单") == ""


class TestCleanAnswerText:
    def test_strips_self_reported_source(self):
        raw = "结论在这里。\n\n---\n参考来源：某卡"
        assert clean_answer_text(raw) == "结论在这里。"

    def test_strips_disclaimer(self):
        raw = "正文\n\n> 💡 如有疑问请以实际系统操作为准。"
        assert clean_answer_text(raw) == "正文"

    def test_keeps_body(self):
        assert clean_answer_text("普通答案") == "普通答案"


class TestBeautify:
    def test_bold_heading_line(self):
        out = beautify_answer_markdown("**关键限制**：\n1. 内容")
        assert "**关键限制**" in out

    def test_list_item_bold_title(self):
        out = beautify_answer_markdown("1. 入口：订单管理")
        assert "**入口**" in out

    def test_arrow_spacing(self):
        out = beautify_answer_markdown("订单管理→订单列表")
        assert "订单管理 → 订单列表" in out

    def test_collapse_blank_lines(self):
        out = beautify_answer_markdown("a\n\n\n\nb")
        assert "\n\n\n" not in out

    def test_empty(self):
        assert beautify_answer_markdown("") == ""

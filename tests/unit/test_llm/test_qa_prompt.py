"""问答 Prompt 模板回归测试。

要求持续有效的两点（均来自 2026-11 实测）：
1. 清单类问题必须逐项列全 —— 模型曾对「工单有哪些类型」只答「去页面查看」，
   要点覆盖仅 72%；补上该规则后升到 100%。
2. 必须禁止代码路由、禁止套话、知识库没答案时拒答 —— 防止后续改模板时被删掉。
"""

from src.llm.prompts.qa import (
    QA_SYSTEM_PROMPT,
    build_qa_prompt,
)


class TestQuestionPromptRules:
    """系统提示词应包含的关键规则"""

    def test_list_question_rule_present(self):
        """必须要求清单类问题逐项列出"""
        text = QA_SYSTEM_PROMPT.render()
        assert "有哪些" in text
        assert "逐项列出" in text or "每一项" in text

    def test_forbids_page_only_answer(self):
        """必须禁止只回答'去某页面查看'"""
        text = QA_SYSTEM_PROMPT.render()
        assert "禁止只回答" in text

    def test_forbids_code_routes(self):
        """必须禁止输出以 / 开头的系统路由"""
        text = QA_SYSTEM_PROMPT.render()
        assert "系统路由" in text

    def test_no_answer_fallback_rule(self):
        """知识库没答案时必须拒答，不得编造"""
        text = QA_SYSTEM_PROMPT.render()
        assert "暂时没有资料" in text
        assert "不要编造" in text

    def test_boundary_phrases_preserved(self):
        """边界话术要原样转达，不能编造配置值"""
        text = QA_SYSTEM_PROMPT.render()
        assert "边界话术" in text

    def test_structured_refusal_flag_rule(self):
        """拒答必须由模型显式打 [[NOKB]] 标记（问题清单 #17）。"""
        text = QA_SYSTEM_PROMPT.render()
        assert "[[NOKB]]" in text

    def test_with_kb_example_does_not_teach_entry_fabrication(self):
        """知识库没给入口时，示例不能自带可照抄的具体菜单路径。

        否则模型会把示例里的「订单管理 → 新建订单」当成真入口写进答案，
        接地校验又因为示例出现过而判「可回链」——硬校验形同虚设。
        """
        from src.llm.prompts.qa import QA_SYSTEM_PROMPT
        text = QA_SYSTEM_PROMPT.render()
        # 示例中的路径必须是抽象占位（如「某模块 → 某页面」），
        # 不能是真实业务路径。
        assert "订单管理 → 新建订单" not in text


class TestBuildQaPrompt:
    """构建逻辑测试"""

    def test_empty_context_uses_fallback(self):
        """没有知识时走兜底模板"""
        prompt = build_qa_prompt(question="怎么下单", knowledge_context="")
        assert "这个问题" in prompt or "没有找到" in prompt

    def test_context_rendered(self):
        """有知识时应把内容放进 Prompt"""
        prompt = build_qa_prompt(
            question="怎么下单",
            knowledge_context="【文档1】下单步骤",
        )
        assert "下单步骤" in prompt
        assert "怎么下单" in prompt


class TestPromptFormatLeak:
    """提示词里的格式小节标题不得被模型原样复述进答案（P1-1）。"""

    def test_no_prompts_own_section_titles_that_model_can_copy(self):
        text = QA_SYSTEM_PROMPT.render()
        # 旧提示词用「1. **结论先行**」这种加粗编号小节名，模型会照搬成
        # 答案标题（实测「自定义区字段怎么填」答案把「结论先行/分条给依据/
        # 关键数字加粗」原样输出）。改为自然句表述后不得再出现。
        for forbidden in ("结论先行", "分条给依据", "关键数字加粗"):
            assert forbidden not in text

    def test_keeps_same_topic_examples(self):
        """安全边界第 8 条需保留同主题不同措辞的正例。"""
        text = QA_SYSTEM_PROMPT.render()
        assert "pdf" in text.lower()
        assert "蓝牙打印机" in text
        assert "必须回答" in text

    def test_keeps_partial_coverage_rule(self):
        text = QA_SYSTEM_PROMPT.render()
        assert "未提到" in text
        assert "拼凑" in text

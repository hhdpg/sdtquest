

def test_build_qa_prompt_with_image_uses_screenshot_rule():
    """有截图时应注入截图优先指令，且不走『没找到』兜底"""
    from src.llm.prompts.qa import build_qa_prompt

    prompt = build_qa_prompt(
        question="图片里报的什么问题\n\n【截图内容】错误码 E100",
        knowledge_context="",
        has_image=True,
    )
    assert "截图" in prompt
    assert "优先" in prompt or "依据截图" in prompt


def test_build_qa_prompt_without_image_keeps_fallback():
    from src.llm.prompts.qa import build_qa_prompt

    prompt = build_qa_prompt(question="怎么下单", knowledge_context="", has_image=False)
    assert "没有找到" in prompt or "暂时没有资料" in prompt or "没有与您问题相关" in prompt


def test_image_instruction_overrides_safety_rule():
    """有截图时指令必须明确覆盖安全边界，且告知不得回答没资料"""
    from src.llm.prompts.qa import build_qa_prompt

    prompt = build_qa_prompt(
        question="这是什么报错\n\n【截图内容】Error committing transaction",
        knowledge_context="【卡片】批量导入要求...",
        has_image=True,
    )
    assert "覆盖上面的安全边界" in prompt
    assert "不得" in prompt and "没有资料" in prompt


def test_no_image_has_no_screenshot_exception():
    """无截图时不应出现截图例外，避免普通提问被诱导"""
    from src.llm.prompts.qa import build_qa_prompt

    prompt = build_qa_prompt(
        question="怎么下单", knowledge_context="【卡片】订单管理", has_image=False
    )
    assert "覆盖上面的安全边界" not in prompt

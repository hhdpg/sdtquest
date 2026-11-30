"""QueryRewriter 单元测试。

覆盖：
- 禁用条件（无 manager / 非 glm）
- 首次提问不改写
- 正常改写
- 各种降级路径（异常、过长、跑题、空）
- 历史剔除当前问题
"""

import pytest

from src.domain.models import Message
from src.rag.query_rewrite import MAX_REWRITTEN_CHARS, QueryRewriter


class FakeLLM:
    """可配置返回值的假 LLM。"""

    def __init__(self, result: str = "", error: Exception | None = None):
        self.result = result
        self.error = error
        self.calls = 0

    async def generate(self, prompt, options=None):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.result


class SequenceLLM:
    """按顺序返回多个结果的假 LLM，用于覆盖「改写 + 压缩」两次调用。"""

    def __init__(self, results: list[str], error: Exception | None = None):
        self.results = list(results)
        self.error = error
        self.calls = 0

    async def generate(self, prompt, options=None):
        index = min(self.calls, len(self.results) - 1)
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.results[index]


class FakeManager:
    """只暴露 current 与 llm 的假 provider manager。"""

    def __init__(self, current: str, llm: FakeLLM):
        self.current = current
        self.llm = llm


def _history() -> list[Message]:
    return [
        Message(role="user", content="订单状态有哪几种"),
        Message(role="assistant", content="导入、已下单、已取件、运输中、派送中、已完成"),
    ]


class TestQueryRewriterDisabled:
    """禁用条件：无 manager、本地模型。"""

    def test_no_manager_disabled(self) -> None:
        """没有 provider manager 时不改写"""
        assert QueryRewriter(provider_manager=None).is_enabled() is False

    @pytest.mark.asyncio
    async def test_no_manager_returns_original(self) -> None:
        """禁用时直接返回原文"""
        rewriter = QueryRewriter(provider_manager=None)
        assert await rewriter.rewrite("那第二种呢", _history()) == "那第二种呢"

    def test_local_provider_disabled(self) -> None:
        """本地模型默认不启用改写"""
        rewriter = QueryRewriter(provider_manager=FakeManager("local", FakeLLM()))
        assert rewriter.is_enabled() is False

    @pytest.mark.asyncio
    async def test_local_not_called(self) -> None:
        """本地 provider 下不应发起改写请求"""
        llm = FakeLLM(result="订单状态的第二种是什么")
        rewriter = QueryRewriter(provider_manager=FakeManager("local", llm))
        await rewriter.rewrite("那第二种呢", _history())
        assert llm.calls == 0


class TestQueryRewriterRewrite:
    """GLM 下的改写行为。"""

    @pytest.mark.asyncio
    async def test_first_question_not_rewritten(self) -> None:
        """首次提问无历史，不发请求"""
        llm = FakeLLM(result="不该被调用")
        rewriter = QueryRewriter(provider_manager=FakeManager("glm", llm))
        assert await rewriter.rewrite("怎么下单", []) == "怎么下单"
        assert llm.calls == 0

    @pytest.mark.asyncio
    async def test_rewrite_success(self) -> None:
        """正常改写返回改写结果"""
        llm = FakeLLM(result="订单状态的第二种是什么？")
        rewriter = QueryRewriter(provider_manager=FakeManager("glm", llm))
        result = await rewriter.rewrite("那第二种呢", _history())
        assert result == "订单状态的第二种是什么？"
        assert llm.calls == 1

    @pytest.mark.asyncio
    async def test_llm_error_falls_back(self) -> None:
        """LLM 异常退回原文"""
        llm = FakeLLM(error=RuntimeError("超时"))
        rewriter = QueryRewriter(provider_manager=FakeManager("glm", llm))
        assert await rewriter.rewrite("那第二种呢", _history()) == "那第二种呢"

    @pytest.mark.asyncio
    async def test_too_long_compressed(self) -> None:
        """超长时压缩一次：第一次返回长文，第二次返回问题"""
        long_text = "订单状态" + "很长的解释" * 50  # 254 字，超过 200
        llm = SequenceLLM([long_text, "订单状态的第二种是什么"])
        rewriter = QueryRewriter(provider_manager=FakeManager("glm", llm))
        result = await rewriter.rewrite("那第二种呢", _history())
        assert result == "订单状态的第二种是什么"
        assert llm.calls == 2

    @pytest.mark.asyncio
    async def test_too_long_and_compress_fails(self) -> None:
        """压缩后仍然超长，退回原文"""
        long_text = "订单状态" + "很长的解释" * 50
        llm = SequenceLLM([long_text, "还是很长" * 60])
        rewriter = QueryRewriter(provider_manager=FakeManager("glm", llm))
        assert await rewriter.rewrite("那第二种呢", _history()) == "那第二种呢"

    @pytest.mark.asyncio
    async def test_off_topic_rejected(self) -> None:
        """改写结果与原句实词无交集视为跑题"""
        llm = FakeLLM(result="完全无关的内容")
        rewriter = QueryRewriter(provider_manager=FakeManager("glm", llm))
        assert await rewriter.rewrite("那第二种呢", _history()) == "那第二种呢"

    @pytest.mark.asyncio
    async def test_pronoun_question_accepts_history_rewrite(self) -> None:
        """代词追问的正确改写会换用历史实词，不能被判成跑题

        回归用例：「那第二种呢」全是代词，改写为
        「订单状态中的已下单是什么意思」与原句零字符交集，
        早期实现会把它当跑题丢掉，导致连续对话完全不生效。
        """
        llm = FakeLLM(result="订单状态中的已下单是什么意思")
        rewriter = QueryRewriter(provider_manager=FakeManager("glm", llm))
        result = await rewriter.rewrite("那第二种呢", _history())
        assert result == "订单状态中的已下单是什么意思"

    @pytest.mark.asyncio
    async def test_empty_rejected(self) -> None:
        """空结果退回原文"""
        llm = FakeLLM(result="   ")
        rewriter = QueryRewriter(provider_manager=FakeManager("glm", llm))
        assert await rewriter.rewrite("那第二种呢", _history()) == "那第二种呢"


class TestQueryRewriterHelpers:
    """内部辅助方法的边界行为。"""

    def test_clean_strips_quotes_and_prefix(self) -> None:
        """去掉引号与前缀"""
        cleaned = QueryRewriter._clean('改写结果："订单状态第二种是什么"')
        assert cleaned == "订单状态第二种是什么"

    def test_clean_takes_first_line(self) -> None:
        """多行时只取第一行"""
        assert QueryRewriter._clean("问题一\n这是解释") == "问题一"

    def test_prior_turns_drops_current_question(self) -> None:
        """历史末条等于当前问题时剔除，避免模型误判"""
        history = _history() + [Message(role="user", content="那第二种呢")]
        prior = QueryRewriter._prior_turns("那第二种呢", history)
        assert len(prior) == 2
        assert prior[-1].is_user() is False

    def test_prior_turns_keeps_history_without_dup(self) -> None:
        """历史不含当前问题时完整保留"""
        prior = QueryRewriter._prior_turns("那第二种呢", _history())
        assert len(prior) == 2

    def test_is_sane_bounds(self) -> None:
        """合理性边界：过短、过长、跑题都拒绝"""
        history = _history()
        assert QueryRewriter._is_sane("那", "那第二种呢", history) is False
        assert (
            QueryRewriter._is_sane("第" * (MAX_REWRITTEN_CHARS + 1), "那第二种呢", history)
            is False
        )
        assert QueryRewriter._is_sane("无关内容", "那第二种呢", history) is False
        assert QueryRewriter._is_sane("那第二种订单状态是什么", "那第二种呢", history) is True

    def test_is_sane_pronoun_uses_history(self) -> None:
        """原句全是代词时，以与历史有交集判断，而非与原句比"""
        history = _history()
        # 与历史重合 → 接受
        assert QueryRewriter._is_sane("订单状态中的已下单是什么意思", "那第二种呢", history) is True
        # 与历史不重合 → 拒绝
        assert QueryRewriter._is_sane("完全无关的内容", "那第二种呢", history) is False
        # 无历史可参照 → 拒绝
        assert QueryRewriter._is_sane("订单状态中的已下单是什么意思", "那第二种呢", []) is False

    def test_is_sane_content_question_uses_bigrams(self) -> None:
        """含实词的问句按实词二元组判断，避免单字共享造成误判"""
        history = _history()
        assert QueryRewriter._is_sane("订单状态怎么取消", "订单状态怎么取消", history) is True
        # 「月结卡怎么配置」与原句只共享「怎」字，应判跑题
        assert QueryRewriter._is_sane("月结卡怎么配置", "订单状态怎么取消", history) is False

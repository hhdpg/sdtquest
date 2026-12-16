"""BotHandler 单元测试。

测试消息处理器的所有功能:
- @提及检测和问题提取
- 去重检查
- 限流检查
- 异步调用 QAService
- 异常兜底
- 回答格式化
"""

import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.handler import BotHandler
from src.bot.sender import DingTalkMessageSender
from src.bot.session import SessionManager
from src.domain.enums import AnswerStatus, QuestionCategory
from src.domain.models import Answer
from src.services.qa_service import QAService


class TestBotHandler:
    """BotHandler 单元测试"""

    @pytest.fixture
    def mock_qa_service(self) -> MagicMock:
        """创建 Mock QAService"""
        service = MagicMock(spec=QAService)
        service.ask = AsyncMock(return_value=Answer(
            id="answer_1",
            question_id="q_1",
            text="这是回答内容",
            sources=["来源1", "来源2"],
            confidence=0.85,
            category=QuestionCategory.OPERATION_GUIDE,
            status=AnswerStatus.SUCCESS,
        ))
        return service

    @pytest.fixture
    def mock_sender(self) -> MagicMock:
        """创建 Mock Sender"""
        sender = MagicMock(spec=DingTalkMessageSender)
        sender.send_text = AsyncMock(return_value="hint_msg_id")
        sender.send_markdown = AsyncMock(return_value="answer_msg_id")
        sender.send_thinking_hint = AsyncMock(return_value="hint_msg_id")
        sender.send_error_message = AsyncMock(return_value="error_msg_id")
        sender.update_message = AsyncMock()
        sender.reply_markdown_via_webhook = AsyncMock(return_value="webhook_msg_id")
        sender.send_thinking_hint_via_webhook = AsyncMock(return_value="webhook_hint_id")
        return sender

    @pytest.fixture
    def session_manager(self) -> SessionManager:
        """创建 SessionManager"""
        return SessionManager(max_turns=5, ttl_seconds=300)

    @pytest.fixture
    def handler(
        self,
        mock_qa_service: MagicMock,
        mock_sender: MagicMock,
        session_manager: SessionManager,
    ) -> BotHandler:
        """创建 BotHandler"""
        return BotHandler(
            qa_service=mock_qa_service,
            sender=mock_sender,
            session_manager=session_manager,
            rate_limit_seconds=5,
        )

    def _make_message_data(
        self,
        text: str = "@机器人 如何创建订单?",
        conversation_id: str = "conv_123",
        sender_id: str = "user_456",
        sender_staff_id: str = "staff_456",
        message_id: str = "msg_789",
    ) -> dict:
        """创建测试消息数据"""
        return {
            "conversation_id": conversation_id,
            "sender_id": sender_id,
            "sender_staff_id": sender_staff_id,
            "sender_nick": "测试用户",
            "text": text,
            "message_id": message_id,
            "conversation_type": "2",
        }

    # ====================================================================
    # 问题提取
    # ====================================================================

    def test_extract_question_with_at_mention(self, handler: BotHandler) -> None:
        """测试提取带 @提及的问题"""
        result = handler._extract_question("@机器人 如何创建订单?")
        assert result == "如何创建订单?"

    def test_extract_question_with_multiple_at(self, handler: BotHandler) -> None:
        """测试提取带多个 @的问题"""
        result = handler._extract_question("@张三 @机器人 怎么操作?")
        assert result == "怎么操作?"

    def test_extract_question_without_at(self, handler: BotHandler) -> None:
        """测试提取不带 @的问题"""
        result = handler._extract_question("如何创建订单?")
        assert result == "如何创建订单?"

    def test_extract_question_with_whitespace(self, handler: BotHandler) -> None:
        """测试去除多余空白"""
        result = handler._extract_question("  @机器人   如何  创建  订单?  ")
        assert result == "如何 创建 订单?"

    def test_extract_question_empty(self, handler: BotHandler) -> None:
        """测试空文本"""
        result = handler._extract_question("")
        assert result == ""

    def test_extract_question_only_at(self, handler: BotHandler) -> None:
        """测试只有 @没有实际问题"""
        result = handler._extract_question("@机器人")
        assert result == ""

    def test_extract_question_only_at_with_spaces(self, handler: BotHandler) -> None:
        """测试 @后只有空白"""
        result = handler._extract_question("@机器人   ")
        assert result == ""

    # ====================================================================
    # 去重检查
    # ====================================================================

    @pytest.mark.asyncio
    async def test_is_duplicate_first_time(self, handler: BotHandler) -> None:
        """测试首次消息不重复"""
        result = await handler._is_duplicate("msg_1")
        assert result is False

    @pytest.mark.asyncio
    async def test_is_duplicate_same_id(self, handler: BotHandler) -> None:
        """测试相同消息 ID 被判定为重复"""
        await handler._is_duplicate("msg_1")
        result = await handler._is_duplicate("msg_1")
        assert result is True

    @pytest.mark.asyncio
    async def test_is_duplicate_different_ids(self, handler: BotHandler) -> None:
        """测试不同消息 ID 不重复"""
        await handler._is_duplicate("msg_1")
        result = await handler._is_duplicate("msg_2")
        assert result is False

    # ====================================================================
    # 限流检查
    # ====================================================================

    @pytest.mark.asyncio
    async def test_is_rate_limited_first_time(self, handler: BotHandler) -> None:
        """测试首次提问不限流"""
        result = await handler._is_rate_limited("user_1")
        assert result is False

    @pytest.mark.asyncio
    async def test_is_rate_limited_within_interval(self, handler: BotHandler) -> None:
        """测试间隔内限流"""
        await handler._update_rate_limit("user_1")
        result = await handler._is_rate_limited("user_1")
        assert result is True

    @pytest.mark.asyncio
    async def test_is_rate_limited_after_interval(self, handler: BotHandler) -> None:
        """测试间隔后不限流"""
        handler.rate_limiter._last["user_1"] = time.time() - 10  # 10 秒前
        result = await handler._is_rate_limited("user_1")
        assert result is False

    # ====================================================================
    # 完整消息处理流程
    # ====================================================================

    @pytest.mark.asyncio
    async def test_on_message_success(
        self, handler: BotHandler, mock_qa_service: MagicMock, mock_sender: MagicMock
    ) -> None:
        """测试成功的消息处理流程"""
        message_data = self._make_message_data()
        await handler.on_message(message_data)

        # 验证调用了 QAService
        mock_qa_service.ask.assert_called_once()

        # 验证发送了思考中提示
        mock_sender.send_thinking_hint.assert_called_once()

        # 验证发送了回答（无 webhook 时走群发接口），并 @ 提问人
        mock_sender.send_markdown.assert_called_once()
        call_kwargs = mock_sender.send_markdown.call_args.kwargs
        assert call_kwargs["at_user_ids"] == ["staff_456"]
        assert call_kwargs["conversation_id"] == "conv_123"

    @pytest.mark.asyncio
    async def test_on_message_empty_question(
        self, handler: BotHandler, mock_qa_service: MagicMock
    ) -> None:
        """测试空问题不处理"""
        message_data = self._make_message_data(text="@机器人")
        await handler.on_message(message_data)

        # 不应调用 QAService
        mock_qa_service.ask.assert_not_called()

    @pytest.mark.asyncio
    async def test_on_message_duplicate_ignored(
        self, handler: BotHandler, mock_qa_service: MagicMock
    ) -> None:
        """测试重复消息被忽略"""
        message_data = self._make_message_data()

        # 第一次处理
        await handler.on_message(message_data)
        assert mock_qa_service.ask.call_count == 1

        # 第二次相同消息 ID 应被忽略
        await handler.on_message(message_data)
        assert mock_qa_service.ask.call_count == 1  # 没有增加

    @pytest.mark.asyncio
    async def test_on_message_rate_limited(
        self, handler: BotHandler, mock_qa_service: MagicMock, mock_sender: MagicMock
    ) -> None:
        """测试限流消息"""
        message_data = self._make_message_data()

        # 第一次处理
        await handler.on_message(message_data)
        assert mock_qa_service.ask.call_count == 1

        # 立即再发（应被限流），用不同 message_id
        message_data["message_id"] = "msg_different"
        await handler.on_message(message_data)
        assert mock_qa_service.ask.call_count == 1  # 限流，未调用

        # 验证发送了限流提示
        assert mock_sender.send_text.call_count == 1

    @pytest.mark.asyncio
    async def test_on_message_session_history_updated(
        self, handler: BotHandler, session_manager: SessionManager
    ) -> None:
        """测试会话历史被正确更新（键为「群+发送人」，防群内串味）"""
        message_data = self._make_message_data(text="@机器人 如何创建订单?")
        await handler.on_message(message_data)

        history = await session_manager.get_history("conv_123:user_456")
        assert len(history) == 2  # user + assistant
        assert history[0].role == "user"
        assert history[0].content == "如何创建订单?"
        assert history[1].role == "assistant"

    # ====================================================================
    # 异常处理
    # ====================================================================

    @pytest.mark.asyncio
    async def test_on_message_llm_error(
        self, handler: BotHandler, mock_qa_service: MagicMock, mock_sender: MagicMock
    ) -> None:
        """测试 LLM 服务错误"""
        from src.domain.exceptions import LLMServiceError

        mock_qa_service.ask = AsyncMock(side_effect=LLMServiceError("LLM 错误"))
        message_data = self._make_message_data()
        await handler.on_message(message_data)

        # 应发送错误消息（无 webhook 时走 send_error_message）
        mock_sender.send_error_message.assert_called_once()
        call_args = mock_sender.send_error_message.call_args
        assert "服务繁忙" in call_args[0][1]

    @pytest.mark.asyncio
    async def test_on_message_processing_error(
        self, handler: BotHandler, mock_qa_service: MagicMock, mock_sender: MagicMock
    ) -> None:
        """测试问题处理错误"""
        from src.domain.exceptions import QuestionProcessingError

        mock_qa_service.ask = AsyncMock(side_effect=QuestionProcessingError("处理失败"))
        message_data = self._make_message_data()
        await handler.on_message(message_data)

        # 应发送错误消息
        mock_sender.send_error_message.assert_called_once()

    @pytest.mark.asyncio
    async def test_on_message_unknown_error(
        self, handler: BotHandler, mock_qa_service: MagicMock, mock_sender: MagicMock
    ) -> None:
        """测试未知错误"""
        mock_qa_service.ask = AsyncMock(side_effect=RuntimeError("未知错误"))
        message_data = self._make_message_data()
        await handler.on_message(message_data)

        # 应发送通用错误消息
        mock_sender.send_error_message.assert_called_once()
        call_args = mock_sender.send_error_message.call_args
        assert "暂时无法回答" in call_args[0][1]

    @pytest.mark.asyncio
    async def test_on_message_hint_send_fails(
        self, handler: BotHandler, mock_qa_service: MagicMock, mock_sender: MagicMock
    ) -> None:
        """测试发送思考提示失败不影响主流程"""
        mock_sender.send_thinking_hint = AsyncMock(side_effect=Exception("发送失败"))
        message_data = self._make_message_data()
        await handler.on_message(message_data)

        # 即使提示发送失败，回答仍应发送
        mock_sender.send_markdown.assert_called_once()

    # ====================================================================
    # 回答格式化
    # ====================================================================

    def test_format_answer_with_sources(self, handler: BotHandler) -> None:
        """测试带引用来源的回答格式化：不展示来源，只保留正文和免责声明"""
        answer = Answer(
            id="a_1",
            question_id="q_1",
            text="回答内容",
            sources=["来源1", "来源2"],
            confidence=0.85,
            status=AnswerStatus.SUCCESS,
        )

        formatted = handler._format_answer(answer)
        assert "回答内容" in formatted
        assert "来源1" not in formatted
        assert "来源2" not in formatted
        assert "参考来源" not in formatted
        assert "实际系统操作为准" in formatted

    def test_format_answer_without_sources(self, handler: BotHandler) -> None:
        """测试无引用来源的回答格式化"""
        answer = Answer(
            id="a_1",
            question_id="q_1",
            text="回答内容",
            sources=[],
            confidence=0.85,
            status=AnswerStatus.SUCCESS,
        )

        formatted = handler._format_answer(answer)
        assert "回答内容" in formatted
        assert "参考来源" not in formatted
        assert "实际系统操作为准" in formatted

    def test_format_answer_strips_llm_self_reported_sources(
        self, handler: BotHandler
    ) -> None:
        """测试 LLM 自行输出的来源被清理"""
        answer = Answer(
            id="a_1",
            question_id="q_1",
            text="回答内容\n\n---\n**参考来源:**\n- 知识卡片A",
            sources=["知识卡片A"],
            confidence=0.85,
            status=AnswerStatus.SUCCESS,
        )

        formatted = handler._format_answer(answer)
        assert "参考来源" not in formatted
        assert "知识卡片A" not in formatted
        assert "实际系统操作为准" in formatted

    # ====================================================================
    # 问题长度截断
    # ====================================================================

    @pytest.mark.asyncio
    async def test_on_message_truncates_long_question(
        self, handler: BotHandler, mock_qa_service: MagicMock
    ) -> None:
        """测试过长问题被截断"""
        handler.max_question_length = 10
        message_data = self._make_message_data(text="这是一个非常长的问题" * 5)
        await handler.on_message(message_data)

        # QAService 应被调用，但问题被截断
        mock_qa_service.ask.assert_called_once()
        call_args = mock_qa_service.ask.call_args
        assert len(call_args[1]["question_text"]) <= 10

    # ====================================================================
    # @提问人 与 webhook 回复
    # ====================================================================

    @pytest.mark.asyncio
    async def test_reply_at_asker(
        self, handler: BotHandler, mock_qa_service: MagicMock, mock_sender: MagicMock
    ) -> None:
        """回答时应在 at_user_ids 中包含提问人的真实 userId（staffId）"""
        message_data = self._make_message_data(sender_id="user_999", sender_staff_id="staff_999")
        await handler.on_message(message_data)

        call_kwargs = mock_sender.send_markdown.call_args.kwargs
        assert call_kwargs["at_user_ids"] == ["staff_999"]

    @pytest.mark.asyncio
    async def test_no_at_when_staff_id_missing(
        self, handler: BotHandler, mock_qa_service: MagicMock, mock_sender: MagicMock
    ) -> None:
        """缺少 staffId 时不应 @ 加密的 openId

        回归保护: sender_id 是钉钉加密 openId（形如 $:LWCP_v1:$...），
        用于 @ 会在群里显示成一串乱码编码。
        """
        message_data = self._make_message_data(
            sender_id="$:LWCP_v1:$3yhDHFQatM8MPaySaJM", sender_staff_id=""
        )
        await handler.on_message(message_data)

        call_kwargs = mock_sender.send_markdown.call_args.kwargs
        assert call_kwargs["at_user_ids"] is None

    @pytest.mark.asyncio
    async def test_uses_webhook_when_available(
        self, handler: BotHandler, mock_qa_service: MagicMock, mock_sender: MagicMock
    ) -> None:
        """存在 session_webhook 时应优先走 webhook 通道，并 @ 提问人"""
        message_data = self._make_message_data(sender_id="user_999", sender_staff_id="staff_999")
        message_data["session_webhook"] = "https://oapi.dingtalk.com/robot/sendBySession?session=xyz"

        await handler.on_message(message_data)

        mock_sender.reply_markdown_via_webhook.assert_called_once()
        call_kwargs = mock_sender.reply_markdown_via_webhook.call_args.kwargs
        assert call_kwargs["at_user_ids"] == ["staff_999"]
        assert call_kwargs["webhook_url"].endswith("session=xyz")
        # 走 webhook 后不应再走群发接口
        mock_sender.send_markdown.assert_not_called()

    @pytest.mark.asyncio
    async def test_falls_back_when_webhook_fails(
        self, handler: BotHandler, mock_qa_service: MagicMock, mock_sender: MagicMock
    ) -> None:
        """webhook 失败时应回退到群发接口，保证回答不丢"""
        mock_sender.reply_markdown_via_webhook = AsyncMock(
            side_effect=Exception("webhook 失效")
        )
        message_data = self._make_message_data(sender_id="user_999", sender_staff_id="staff_999")
        message_data["session_webhook"] = "https://example.com/sendBySession"

        await handler.on_message(message_data)

        mock_sender.send_markdown.assert_called_once()
        assert mock_sender.send_markdown.call_args.kwargs["at_user_ids"] == ["staff_999"]

    @pytest.mark.asyncio
    async def test_skip_when_not_at_bot(
        self, handler: BotHandler, mock_qa_service: MagicMock, mock_sender: MagicMock
    ) -> None:
        """消息明确未 @ 机器人时应跳过，避免群里任意消息触发回答"""
        message_data = self._make_message_data(text="大家好")
        message_data["is_in_at_list"] = False

        await handler.on_message(message_data)

        mock_qa_service.ask.assert_not_called()
        mock_sender.send_thinking_hint.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_when_at_bot(
        self, handler: BotHandler, mock_qa_service: MagicMock, mock_sender: MagicMock
    ) -> None:
        """消息明确 @ 机器人时应正常处理"""
        message_data = self._make_message_data()
        message_data["is_in_at_list"] = True

        await handler.on_message(message_data)

        mock_qa_service.ask.assert_called_once()

    @pytest.mark.asyncio
    async def test_process_when_at_flag_missing(
        self, handler: BotHandler, mock_qa_service: MagicMock, mock_sender: MagicMock
    ) -> None:
        """字段缺失时不应拦截（兼容不同钉钉版本）"""
        message_data = self._make_message_data()
        # 不设置 is_in_at_list

        await handler.on_message(message_data)

        mock_qa_service.ask.assert_called_once()


class TestDutyIntegration:
    """值班登记与未命中 @值班人"""

    @pytest.fixture
    def mock_duty(self) -> MagicMock:
        from src.services.duty_service import RegisterResult

        duty = MagicMock()
        duty.get_duty_for = MagicMock(return_value={"staff_id": "duty_1", "nick": "值班人"})
        duty.describe_rotation = MagicMock(
            return_value=[(__import__("datetime").date(2026, 11, 30), {"staff_id": "s1", "nick": "张三"})]
        )
        duty.register_from_message = MagicMock(
            return_value=RegisterResult(ok=True, members=[{"staff_id": "s1", "nick": "张三"}])
        )
        return duty

    def _make_sender(self) -> MagicMock:
        sender = MagicMock(spec=DingTalkMessageSender)
        sender.send_text = AsyncMock(return_value="id")
        sender.send_markdown = AsyncMock(return_value="id")
        sender.send_thinking_hint = AsyncMock(return_value="id")
        sender.send_error_message = AsyncMock(return_value="id")
        sender.reply_markdown_via_webhook = AsyncMock(return_value="id")
        sender.send_thinking_hint_via_webhook = AsyncMock(return_value="id")
        return sender

    def _make_handler(self, qa_service, sender, duty, admin_ids=None) -> BotHandler:
        return BotHandler(
            qa_service=qa_service,
            sender=sender,
            session_manager=SessionManager(max_turns=5, ttl_seconds=300),
            rate_limit_seconds=0,
            duty_service=duty,
            duty_admin_ids=admin_ids,
        )

    def _msg(self, text: str, at_users=None) -> dict:
        return {
            "conversation_id": "conv_1",
            "sender_id": "user_1",
            "sender_staff_id": "staff_1",
            "sender_nick": "发起人",
            "text": text,
            "message_id": "msg_1",
            "conversation_type": "2",
            "at_users": at_users or [],
        }

    @pytest.mark.asyncio
    async def test_no_match_ats_duty(self, mock_duty: MagicMock) -> None:
        """未命中知识时应追加 @ 今日值班人"""
        qa = MagicMock(spec=QAService)
        qa.ask = AsyncMock(return_value=Answer(
            id="a1", question_id="q1", text="未找到相关内容",
            status=AnswerStatus.NO_MATCH, confidence=0.0,
        ))
        sender = self._make_sender()
        handler = self._make_handler(qa, sender, mock_duty)

        await handler.on_message(self._msg("一个没有知识的问题"))

        kwargs = sender.send_markdown.call_args.kwargs
        assert "staff_1" in kwargs["at_user_ids"]
        assert "duty_1" in kwargs["at_user_ids"]
        assert "今日值班" in kwargs["text"]

    @pytest.mark.asyncio
    async def test_success_does_not_at_duty(self, mock_duty: MagicMock) -> None:
        """命中知识时不应 @ 值班人"""
        qa = MagicMock(spec=QAService)
        qa.ask = AsyncMock(return_value=Answer(
            id="a1", question_id="q1", text="答案",
            status=AnswerStatus.SUCCESS, confidence=0.9,
        ))
        sender = self._make_sender()
        handler = self._make_handler(qa, sender, mock_duty)

        await handler.on_message(self._msg("正常问题"))

        kwargs = sender.send_markdown.call_args.kwargs
        assert kwargs["at_user_ids"] == ["staff_1"]
        mock_duty.get_duty_for.assert_not_called()

    @pytest.mark.asyncio
    async def test_success_carries_feedback_hint(self, mock_duty: MagicMock) -> None:
        """成功回答也要带「没用」反馈入口

        success 也可能是答非所问，只有用户标「没用」才能被发现，
        所以反馈提示不能只挂在未命中回复上。
        """
        qa = MagicMock(spec=QAService)
        qa.ask = AsyncMock(return_value=Answer(
            id="a1", question_id="q1", text="答案",
            status=AnswerStatus.SUCCESS, confidence=0.9,
        ))
        sender = self._make_sender()
        handler = self._make_handler(qa, sender, mock_duty)

        await handler.on_message(self._msg("正常问题"))

        text = sender.send_markdown.call_args.kwargs["text"]
        assert "没用" in text

    @pytest.mark.asyncio
    async def test_registration_intercepted(self, mock_duty: MagicMock) -> None:
        """值班登记消息应拦截，不进入问答"""
        qa = MagicMock(spec=QAService)
        qa.ask = AsyncMock()
        sender = self._make_sender()
        handler = self._make_handler(qa, sender, mock_duty)

        await handler.on_message(self._msg(
            "本周值班 @张三",
            at_users=[{"staff_id": "s1", "nick": "张三", "dingtalk_id": "d1"}],
        ))

        mock_duty.register_from_message.assert_called_once()
        qa.ask.assert_not_called()
        assert "已登记" in sender.send_markdown.call_args.kwargs["text"]

    @pytest.mark.asyncio
    async def test_registration_denied_for_non_admin(self, mock_duty: MagicMock) -> None:
        """配置了管理员白名单时，非管理员登记被拒绝"""
        qa = MagicMock(spec=QAService)
        qa.ask = AsyncMock()
        sender = self._make_sender()
        handler = self._make_handler(qa, sender, mock_duty, admin_ids=["someone_else"])

        await handler.on_message(self._msg(
            "值班 @张三",
            at_users=[{"staff_id": "s1", "nick": "张三", "dingtalk_id": "d1"}],
        ))

        mock_duty.register_from_message.assert_not_called()
        assert "仅管理员" in sender.send_markdown.call_args.kwargs["text"]

    @pytest.mark.asyncio
    async def test_normal_question_not_treated_as_registration(
        self, mock_duty: MagicMock
    ) -> None:
        """含「值班」二字但未 @ 人时，照常走问答"""
        qa = MagicMock(spec=QAService)
        qa.ask = AsyncMock(return_value=Answer(
            id="a1", question_id="q1", text="答案",
            status=AnswerStatus.SUCCESS, confidence=0.9,
        ))
        sender = self._make_sender()
        handler = self._make_handler(qa, sender, mock_duty)

        await handler.on_message(self._msg("值班室在哪"))

        qa.ask.assert_called_once()
        mock_duty.register_from_message.assert_not_called()


class TestImageMessage:
    """截图消息处理"""

    def _sender(self) -> MagicMock:
        s = MagicMock(spec=DingTalkMessageSender)
        s.send_text = AsyncMock(return_value="id")
        s.send_markdown = AsyncMock(return_value="id")
        s.send_thinking_hint = AsyncMock(return_value="id")
        s.send_error_message = AsyncMock(return_value="id")
        s.reply_markdown_via_webhook = AsyncMock(return_value="id")
        s.send_thinking_hint_via_webhook = AsyncMock(return_value="id")
        return s

    def _handler(self, qa, sender, vision) -> BotHandler:
        return BotHandler(
            qa_service=qa, sender=sender,
            session_manager=SessionManager(max_turns=5, ttl_seconds=300),
            rate_limit_seconds=0, vision_service=vision,
        )

    def _msg(self, text="", image_codes=None) -> dict:
        return {
            "conversation_id": "conv_1", "sender_id": "u1", "sender_staff_id": "s1",
            "sender_nick": "用户", "text": text, "message_id": "m1",
            "conversation_type": "2", "image_codes": image_codes or [],
        }

    def _vision_ok(self, text="【内容】报错页"):
        from src.services.vision_service import VisionResult
        v = MagicMock()
        v.enabled = True
        v.describe_images = AsyncMock(return_value=VisionResult(text=text, ok=True))
        return v

    @pytest.mark.asyncio
    async def test_pure_image_passes_context(self) -> None:
        """纯图片消息：识别出文字后以占位问题继续问答"""
        qa = MagicMock(spec=QAService)
        qa.ask = AsyncMock(return_value=Answer(
            id="a", question_id="q", text="答案",
            status=AnswerStatus.SUCCESS, confidence=0.9,
        ))
        handler = self._handler(qa, self._sender(), self._vision_ok())

        await handler.on_message(self._msg(text="", image_codes=["c1"]))

        qa.ask.assert_called_once()
        kwargs = qa.ask.call_args.kwargs
        assert kwargs["image_context"] == "【内容】报错页"
        assert kwargs["question_text"]  # 占位问题非空

    @pytest.mark.asyncio
    async def test_text_and_image(self) -> None:
        qa = MagicMock(spec=QAService)
        qa.ask = AsyncMock(return_value=Answer(
            id="a", question_id="q", text="答案",
            status=AnswerStatus.SUCCESS, confidence=0.9,
        ))
        handler = self._handler(qa, self._sender(), self._vision_ok())

        await handler.on_message(self._msg(text="这个报错怎么办", image_codes=["c1"]))

        kwargs = qa.ask.call_args.kwargs
        assert kwargs["question_text"] == "这个报错怎么办"
        assert kwargs["image_context"] == "【内容】报错页"

    @pytest.mark.asyncio
    async def test_vision_fail_no_qa(self) -> None:
        """识别失败：提示用户，不进问答"""
        from src.services.vision_service import VisionResult
        qa = MagicMock(spec=QAService)
        qa.ask = AsyncMock()
        sender = self._sender()
        vision = MagicMock()
        vision.enabled = True
        vision.describe_images = AsyncMock(
            return_value=VisionResult(text="", ok=False, error="下载失败")
        )
        handler = self._handler(qa, sender, vision)

        await handler.on_message(self._msg(text="", image_codes=["c1"]))

        qa.ask.assert_not_called()
        sender.send_markdown.assert_called_once()
        assert "没" in sender.send_markdown.call_args.kwargs["text"]

    @pytest.mark.asyncio
    async def test_no_vision_service_still_replies(self) -> None:
        """未装配视觉服务但收到图片：给出提示而非静默"""
        qa = MagicMock(spec=QAService)
        qa.ask = AsyncMock()
        sender = self._sender()
        handler = self._handler(qa, sender, None)

        await handler.on_message(self._msg(text="", image_codes=["c1"]))

        qa.ask.assert_not_called()
        sender.send_markdown.assert_called_once()

    @pytest.mark.asyncio
    async def test_empty_text_no_image_skips(self) -> None:
        """文本为空且无图片：直接跳过，不回复"""
        qa = MagicMock(spec=QAService)
        qa.ask = AsyncMock()
        sender = self._sender()
        handler = self._handler(qa, sender, self._vision_ok())

        await handler.on_message(self._msg(text="", image_codes=[]))

        qa.ask.assert_not_called()
        sender.send_markdown.assert_not_called()


class TestImageRecall:
    """先发图、再单独追问图片内容"""

    def _sender(self) -> MagicMock:
        s = MagicMock(spec=DingTalkMessageSender)
        for m in ["send_text", "send_markdown", "send_thinking_hint",
                  "send_error_message", "reply_markdown_via_webhook",
                  "send_thinking_hint_via_webhook"]:
            setattr(s, m, AsyncMock(return_value="id"))
        return s

    def _handler(self, qa, sender, vision) -> BotHandler:
        return BotHandler(
            qa_service=qa, sender=sender,
            session_manager=SessionManager(max_turns=5, ttl_seconds=300),
            rate_limit_seconds=0, vision_service=vision,
        )

    def _msg(self, text, image_codes=None, mid="m1") -> dict:
        return {
            "conversation_id": "conv_1", "sender_id": "u1", "sender_staff_id": "s1",
            "sender_nick": "用户", "text": text, "message_id": mid,
            "conversation_type": "2", "image_codes": image_codes or [],
        }

    def _vision(self, text="【关键信息】错误 E100"):
        from src.services.vision_service import VisionResult
        v = MagicMock()
        v.enabled = True
        v.describe_images = AsyncMock(return_value=VisionResult(text=text, ok=True))
        return v

    @pytest.mark.asyncio
    async def test_followup_uses_cached_image(self) -> None:
        """先发图，再只发『图片里报什么』，应复用上次截图内容"""
        qa = MagicMock(spec=QAService)
        qa.ask = AsyncMock(return_value=Answer(
            id="a", question_id="q", text="答案是 E100",
            status=AnswerStatus.SUCCESS, confidence=0.9,
        ))
        vision = self._vision()
        handler = self._handler(qa, self._sender(), vision)

        # 第一条：发图
        await handler.on_message(self._msg("", image_codes=["c1"], mid="m1"))
        # 第二条：只发文字问图
        await handler.on_message(self._msg("图片里报的什么问题", mid="m2"))

        vision.describe_images.assert_awaited_once()  # 只识别一次
        last_kwargs = qa.ask.call_args.kwargs
        assert last_kwargs["image_context"] == "【关键信息】错误 E100"

    @pytest.mark.asyncio
    async def test_followup_no_cache_passes_empty(self) -> None:
        """没有历史截图时，追问图片不应拿到空上下文报错"""
        qa = MagicMock(spec=QAService)
        qa.ask = AsyncMock(return_value=Answer(
            id="a", question_id="q", text="ok",
            status=AnswerStatus.SUCCESS, confidence=0.9,
        ))
        handler = self._handler(qa, self._sender(), self._vision())

        await handler.on_message(self._msg("图片里报的什么问题", mid="m2"))

        assert qa.ask.call_args.kwargs["image_context"] == ""


class TestFeedback:
    """用户反馈闭环"""

    def _sender(self) -> MagicMock:
        s = MagicMock(spec=DingTalkMessageSender)
        for m in ["send_text", "send_markdown", "send_thinking_hint",
                  "send_error_message", "reply_markdown_via_webhook",
                  "send_thinking_hint_via_webhook"]:
            setattr(s, m, AsyncMock(return_value="id"))
        return s

    def _msg(self, text) -> dict:
        return {
            "conversation_id": "c", "sender_id": "u1", "sender_staff_id": "s1",
            "sender_nick": "用户", "text": text, "message_id": f"m-{text}",
            "conversation_type": "2",
        }

    def test_looks_like_feedback(self) -> None:
        handler = BotHandler(
            qa_service=MagicMock(spec=QAService), sender=self._sender(),
            session_manager=SessionManager(), rate_limit_seconds=0,
        )
        assert handler._looks_like_feedback("已解决")
        assert handler._looks_like_feedback("没用")
        assert not handler._looks_like_feedback("这个问题解决了吗")
        assert not handler._looks_like_feedback("怎么下单")

    def test_looks_like_feedback_tolerates_modifiers(self) -> None:
        """带修饰/标点的反馈也要识别（「已解决，谢谢」「没啥用」）"""
        handler = BotHandler(
            qa_service=MagicMock(spec=QAService), sender=self._sender(),
            session_manager=SessionManager(), rate_limit_seconds=0,
        )
        assert handler._looks_like_feedback("已解决，谢谢")
        assert handler._looks_like_feedback("解决了!")
        assert handler._looks_like_feedback("没用啊")
        assert handler._looks_like_feedback("不好用")
        assert handler._looks_like_feedback("没有用")
        assert handler._looks_like_feedback("没啥用")

    def test_looks_like_feedback_rejects_long_sentence(self) -> None:
        """长句即使含反馈词也不当反馈"""
        handler = BotHandler(
            qa_service=MagicMock(spec=QAService), sender=self._sender(),
            session_manager=SessionManager(), rate_limit_seconds=0,
        )
        assert not handler._looks_like_feedback("之前那个问题还是没有解决怎么办")

    @pytest.mark.asyncio
    async def test_feedback_marks_resolved(self) -> None:
        qa = MagicMock(spec=QAService)
        qa.ask = AsyncMock()
        repo = MagicMock()
        repo.find_latest_unresolved = MagicMock(return_value="rec-1")
        repo.set_feedback = MagicMock(return_value=True)
        qa.question_repo = repo
        sender = self._sender()
        handler = BotHandler(
            qa_service=qa, sender=sender, session_manager=SessionManager(),
            rate_limit_seconds=0,
        )

        await handler.on_message(self._msg("已解决"))

        repo.set_feedback.assert_called_once_with("rec-1", "resolved")
        qa.ask.assert_not_called()
        assert "已解决" in sender.send_markdown.call_args.kwargs["text"]

    @pytest.mark.asyncio
    async def test_feedback_marks_useless(self) -> None:
        qa = MagicMock(spec=QAService)
        qa.ask = AsyncMock()
        repo = MagicMock()
        repo.find_latest_unresolved = MagicMock(return_value="rec-2")
        repo.set_feedback = MagicMock(return_value=True)
        qa.question_repo = repo
        sender = self._sender()
        handler = BotHandler(
            qa_service=qa, sender=sender, session_manager=SessionManager(),
            rate_limit_seconds=0,
        )

        await handler.on_message(self._msg("没用"))

        repo.set_feedback.assert_called_once_with("rec-2", "useless")

    @pytest.mark.asyncio
    async def test_feedback_no_x_yong_marks_useless(self) -> None:
        """「没有用」含正向词「有用」，必须判为负面（回归）"""
        qa = MagicMock(spec=QAService)
        qa.ask = AsyncMock()
        repo = MagicMock()
        repo.find_latest_unresolved = MagicMock(return_value="rec-3")
        repo.set_feedback = MagicMock(return_value=True)
        qa.question_repo = repo
        handler = BotHandler(
            qa_service=qa, sender=self._sender(), session_manager=SessionManager(),
            rate_limit_seconds=0,
        )

        await handler.on_message(self._msg("没有用"))

        repo.set_feedback.assert_called_once_with("rec-3", "useless")


class TestCardReply:
    """互动卡片回复路径（流式 + 按钮反馈）。"""

    def _sender(self):
        s = MagicMock(spec=DingTalkMessageSender)
        for m in ["send_text", "send_markdown", "send_thinking_hint", "send_error_message",
                  "reply_markdown_via_webhook", "send_thinking_hint_via_webhook"]:
            setattr(s, m, AsyncMock(return_value="id"))
        return s

    def _card(self, enabled=True, track="track-1"):
        card = MagicMock()
        card.enabled = enabled
        card.create_and_deliver = AsyncMock(return_value=track)
        card.stream_text = AsyncMock()
        card.finish = AsyncMock()
        return card

    def _qa(self):
        qa = MagicMock(spec=QAService)

        async def _ask(**kwargs):
            on_chunk = kwargs.get("on_chunk")
            if on_chunk:
                await on_chunk("片段一")
                await on_chunk("片段一")
            return Answer(
                id="rec-1", question_id="q", text="完整回答",
                sources=[], status=AnswerStatus.SUCCESS,
                category=QuestionCategory.GENERAL,
            )

        qa.ask = _ask
        return qa

    def _msg(self, text="怎么下单"):
        return {
            "conversation_id": "c", "sender_id": "u1", "sender_staff_id": "s1",
            "sender_nick": "用户", "text": text, "message_id": f"m-{text}",
            "conversation_type": "2",
        }

    @pytest.mark.asyncio
    async def test_card_path_streams_and_finishes(self):
        card = self._card()
        sender = self._sender()
        handler = BotHandler(
            qa_service=self._qa(), sender=sender, session_manager=SessionManager(),
            rate_limit_seconds=0, card_client=card,
        )

        await handler.on_message(self._msg())

        card.create_and_deliver.assert_awaited_once()
        # 去重：重复片段只刷一次
        assert card.stream_text.await_count == 1
        card.finish.assert_awaited_once()
        # 卡片成功时不回退 markdown 回答
        assert sender.reply_markdown_via_webhook.await_count == 0

    @pytest.mark.asyncio
    async def test_card_disabled_falls_back_to_markdown(self):
        card = self._card(enabled=False)
        sender = self._sender()
        handler = BotHandler(
            qa_service=self._qa(), sender=sender, session_manager=SessionManager(),
            rate_limit_seconds=0, card_client=card,
        )

        await handler.on_message(self._msg())

        card.create_and_deliver.assert_not_awaited()
        assert sender.send_markdown.await_count >= 1

    @pytest.mark.asyncio
    async def test_card_finish_failure_falls_back(self):
        card = self._card()
        card.finish = AsyncMock(side_effect=RuntimeError("卡片挂了"))
        sender = self._sender()
        handler = BotHandler(
            qa_service=self._qa(), sender=sender, session_manager=SessionManager(),
            rate_limit_seconds=0, card_client=card,
        )

        await handler.on_message(self._msg())

        # 卡片完结失败 → 回退 markdown
        assert sender.send_markdown.await_count >= 1

    @pytest.mark.asyncio
    async def test_card_create_failure_falls_back(self):
        card = self._card(track="")
        sender = self._sender()
        handler = BotHandler(
            qa_service=self._qa(), sender=sender, session_manager=SessionManager(),
            rate_limit_seconds=0, card_client=card,
        )

        await handler.on_message(self._msg())

        card.stream_text.assert_not_awaited()
        card.finish.assert_not_awaited()
        assert sender.send_markdown.await_count >= 1

    @pytest.mark.asyncio
    async def test_card_success_omits_text_feedback_hint(self):
        """走卡片时正文不再追加「请回已解决」文本指令（按钮承载）"""
        card = self._card()
        handler = BotHandler(
            qa_service=self._qa(), sender=self._sender(),
            session_manager=SessionManager(), rate_limit_seconds=0,
            card_client=card,
        )

        await handler.on_message(self._msg())

        final_text = card.finish.await_args.args[1]
        assert "请 @我 回复" not in final_text

    @pytest.mark.asyncio
    async def test_duty_reminder_keeps_name_when_nick_collides(self):
        """提问人与值班人重名时，值班提醒仍显示姓名而非工号

        回归保护: 曾按姓名过滤「提问人」，重名时把值班人姓名一起删掉，
        @ 前缀退回工号，群里显示成 "@01415458"。
        """
        card = self._card()
        sender = self._sender()
        duty = MagicMock()
        duty.get_duty_for = MagicMock(
            return_value={"staff_id": "01415458", "nick": "谢川东"}
        )
        handler = BotHandler(
            qa_service=self._qa(), sender=sender,
            session_manager=SessionManager(), rate_limit_seconds=0,
            card_client=card, duty_service=duty,
        )
        msg = self._msg()
        msg["sender_staff_id"] = "01415465"
        msg["sender_nick"] = "谢川东"
        qa = handler.qa_service
        qa.ask = AsyncMock(return_value=Answer(
            id="a1", question_id="q", text="没资料",
            status=AnswerStatus.NO_MATCH, confidence=0.0,
        ))

        await handler.on_message(msg)

        kwargs = sender.send_markdown.call_args.kwargs
        assert kwargs["at_user_ids"] == ["01415458"]
        assert kwargs["at_names"] == ["谢川东"]

    def test_format_card_content_quotes_question(self):
        """卡片正文：@提问人 + 问题引用 + 正文，无文本反馈指令"""
        handler = BotHandler(
            qa_service=MagicMock(spec=QAService), sender=self._sender(),
            session_manager=SessionManager(), rate_limit_seconds=0,
        )
        answer = Answer(id="a", question_id="q", text="这是回答",
                        status=AnswerStatus.SUCCESS)
        text = handler._format_card_content(answer, "怎么下单", "张三")
        assert "**@张三**" in text
        assert "> 怎么下单" in text
        assert "这是回答" in text
        assert "请 @我 回复" not in text

    def test_format_card_content_without_nick(self):
        handler = BotHandler(
            qa_service=MagicMock(spec=QAService), sender=self._sender(),
            session_manager=SessionManager(), rate_limit_seconds=0,
        )
        answer = Answer(id="a", question_id="q", text="这是回答",
                        status=AnswerStatus.SUCCESS)
        text = handler._format_card_content(answer, "")
        assert "@" not in text
        assert "这是回答" in text

    def test_format_card_content_appends_reference_links(self):
        """卡片正文末尾附可点击参考资料链接"""
        handler = BotHandler(
            qa_service=MagicMock(spec=QAService), sender=self._sender(),
            session_manager=SessionManager(), rate_limit_seconds=0,
        )
        answer = Answer(
            id="a", question_id="q", text="这是回答", status=AnswerStatus.SUCCESS,
            reference_links=[{
                "name": "顺店通操作手册-1202（含供应链服务）",
                "url": "https://sf-alidocs.dingtalk.com/i/nodes/y20BglGWO23R4LXnCDzegxoy8A7depqY",
            }],
        )
        text = handler._format_card_content(answer, "怎么下单", "张三")
        assert "📎 参考资料" in text
        assert "[顺店通操作手册-1202（含供应链服务）](https://sf-alidocs.dingtalk.com/i/nodes/" in text
        # 参考资料在正文之后
        assert text.index("这是回答") < text.index("📎 参考资料")

    def test_format_answer_appends_reference_links(self) -> None:
        """文本回答同样附参考资料，且在免责声明之前"""
        handler = BotHandler(
            qa_service=MagicMock(spec=QAService), sender=self._sender(),
            session_manager=SessionManager(), rate_limit_seconds=0,
        )
        answer = Answer(
            id="a_1", question_id="q_1", text="回答内容",
            status=AnswerStatus.SUCCESS,
            reference_links=[{"name": "手册A", "url": "https://example.com/a"}],
        )
        formatted = handler._format_answer(answer)
        assert "[手册A](https://example.com/a)" in formatted
        assert formatted.index("回答内容") < formatted.index("📎 参考资料")
        assert formatted.index("📎 参考资料") < formatted.index("实际系统操作为准")
        from src.bot.handler import BotHandler as BH
        text = "1. 验证账号：打开页面\n2. 检查开关：确认打开"
        out = BH._beautify_answer_markdown(text)
        assert "**验证账号**：" in out
        assert "**检查开关**：" in out

    def test_beautify_spaces_arrows(self):
        from src.bot.handler import BotHandler as BH
        out = BH._beautify_answer_markdown("业务配置→月结账号→管理")
        assert " → " in out

    def test_beautify_separates_items(self):
        from src.bot.handler import BotHandler as BH
        out = BH._beautify_answer_markdown("1. 甲：一\n2. 乙：二")
        # 条目间补空行
        assert "\n\n" in out

    def test_card_content_uses_at_syntax_when_staff_id(self):
        handler = BotHandler(
            qa_service=MagicMock(spec=QAService), sender=self._sender(),
            session_manager=SessionManager(), rate_limit_seconds=0,
        )
        answer = Answer(id="a", question_id="q", text="回答", status=AnswerStatus.SUCCESS)
        text = handler._format_card_content(answer, "问题", "张三", "s1")
        assert '<a atId="s1">张三</a>' in text

    def test_card_content_falls_back_to_bold_without_staff_id(self):
        handler = BotHandler(
            qa_service=MagicMock(spec=QAService), sender=self._sender(),
            session_manager=SessionManager(), rate_limit_seconds=0,
        )
        answer = Answer(id="a", question_id="q", text="回答", status=AnswerStatus.SUCCESS)
        text = handler._format_card_content(answer, "问题", "张三", "")
        assert "**@张三**" in text
        assert "atId" not in text

    def test_beautify_heading_line(self):
        """独立加粗行提升为小标题段落（去冒号 + 留空行）"""
        from src.bot.handler import BotHandler as BH
        out = BH._beautify_answer_markdown("**关键限制**：\n- 月结卡号必须提前验证")
        assert "**关键限制**\n" in out
        # 标题后有空行分隔
        idx = out.find("**关键限制**")
        assert out[idx + len("**关键限制**")] == "\n"

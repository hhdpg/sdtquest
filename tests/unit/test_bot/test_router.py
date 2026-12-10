"""BotRouter 单元测试。

测试 Stream 连接管理器的功能:
- 初始化
- 回调消息解析
- 停止
- 配置校验
"""

import asyncio

import pytest
from unittest.mock import AsyncMock, MagicMock

from src.bot.handler import BotHandler
from src.bot.router import BotRouter
from src.domain.exceptions import DingTalkAPIError
from src.infrastructure.external.dingtalk_client import DingTalkClient


class TestBotRouter:
    """BotRouter 单元测试"""

    @pytest.fixture
    def mock_handler(self) -> MagicMock:
        """创建 Mock BotHandler"""
        handler = MagicMock(spec=BotHandler)
        handler.on_message = AsyncMock()
        return handler

    @pytest.fixture
    def mock_client(self) -> MagicMock:
        """创建 Mock DingTalkClient"""
        client = MagicMock(spec=DingTalkClient)
        client.app_key = "test_key_123456"
        client.app_secret = "test_secret"
        return client

    @pytest.fixture
    def router(self, mock_handler: MagicMock, mock_client: MagicMock) -> BotRouter:
        """创建 BotRouter"""
        return BotRouter(
            handler=mock_handler,
            client=mock_client,
            max_reconnect_attempts=3,
            base_reconnect_delay=1.0,
        )

    # ====================================================================
    # 初始化
    # ====================================================================

    def test_init_default_client(self, mock_handler: MagicMock) -> None:
        """测试默认创建 DingTalkClient"""
        router = BotRouter(handler=mock_handler)
        assert router.client is not None
        assert isinstance(router.client, DingTalkClient)

    def test_init_custom_client(self, mock_handler: MagicMock, mock_client: MagicMock) -> None:
        """测试传入自定义 client"""
        router = BotRouter(handler=mock_handler, client=mock_client)
        assert router.client is mock_client

    def test_init_properties(self, router: BotRouter) -> None:
        """测试初始化属性"""
        assert router.max_reconnect_attempts == 3
        assert router.base_reconnect_delay == 1.0
        assert router.is_running is False

    # ====================================================================
    # 配置校验
    # ====================================================================

    @pytest.mark.asyncio
    async def test_start_without_credentials(self, mock_handler: MagicMock) -> None:
        """测试未配置凭证时启动报错"""
        client = MagicMock(spec=DingTalkClient)
        client.app_key = ""
        client.app_secret = ""
        router = BotRouter(handler=mock_handler, client=client)

        with pytest.raises(DingTalkAPIError, match="凭证未配置"):
            await router.start()

    # ====================================================================
    # 消息解析
    # ====================================================================

    def test_parse_callback(self, router: BotRouter) -> None:
        """测试解析 Stream 回调消息"""
        callback = MagicMock()
        callback.conversation_id = "conv_123"
        callback.sender_id = "user_456"
        callback.sender_nick = "测试用户"
        callback.text = MagicMock()
        callback.text.content = "@机器人 如何创建订单?"
        callback.get_text_list = MagicMock(return_value=["@机器人 如何创建订单?"])
        callback.message_id = "msg_789"
        callback.conversation_type = "2"
        callback.chatbot_user_id = "bot_001"
        callback.session_webhook = "https://example.com/webhook"
        callback.session_webhook_expired_time = 1234567890

        result = router._parse_callback(callback)

        assert result["conversation_id"] == "conv_123"
        assert result["sender_id"] == "user_456"
        assert result["sender_nick"] == "测试用户"
        assert result["text"] == "@机器人 如何创建订单?"
        assert result["message_id"] == "msg_789"
        assert result["conversation_type"] == "2"

    def test_parse_callback_with_none_text(self, router: BotRouter) -> None:
        """测试解析空文本回调"""
        callback = MagicMock()
        callback.conversation_id = "conv_123"
        callback.sender_id = "user_456"
        callback.sender_nick = "用户"
        callback.text = None
        callback.get_text_list = MagicMock(return_value=[])
        callback.message_id = "msg_789"
        callback.conversation_type = "2"

        result = router._parse_callback(callback)
        assert result["text"] == ""

    def test_parse_callback_with_missing_fields(self, router: BotRouter) -> None:
        """测试解析缺少字段的回调"""
        callback = MagicMock(spec=[])  # 没有任何属性
        callback.conversation_id = "conv_123"

        result = router._parse_callback(callback)
        assert result["conversation_id"] == "conv_123"
        assert result["sender_id"] == ""

    def test_parse_callback_extracts_at_flag_and_webhook(self, router: BotRouter) -> None:
        """解析回调应提取 is_in_at_list 与 session_webhook"""
        callback = MagicMock()
        callback.conversation_id = "conv_123"
        callback.sender_id = "user_1"
        callback.sender_nick = "张三"
        callback.text = MagicMock(content="问题")
        callback.message_id = "msg_1"
        callback.conversation_type = "2"
        callback.chatbot_user_id = "bot_1"
        callback.session_webhook = "https://x/sendBySession?s=1"
        callback.session_webhook_expired_time = 123
        callback.is_in_at_list = True

        result = router._parse_callback(callback)
        assert result["is_in_at_list"] is True
        assert result["session_webhook"] == "https://x/sendBySession?s=1"

    def test_parse_callback_missing_at_flag_is_none(self, router: BotRouter) -> None:
        """缺失 is_in_at_list 时应为 None（而非 False 导致误拦截）"""
        callback = MagicMock(spec=["conversation_id", "sender_id"])
        callback.conversation_id = "conv_123"
        callback.sender_id = "user_1"

        result = router._parse_callback(callback)
        assert result["is_in_at_list"] is None

    def test_sdk_client_class_is_importable(self) -> None:
        """dingtalk-stream SDK 的客户端类名必须与代码一致

        回归保护: 代码曾使用 OpenDingTalkStreamClient，而实际安装的 SDK
        导出的是 DingTalkStreamClient，导致机器人启动时 ImportError 静默失败。
        """
        from dingtalk_stream import DingTalkStreamClient  # noqa: F401

        # 确认代码引用的类可被导入
        import src.bot.router  # noqa: F401

    def test_parse_callback_from_real_callback_message(self, router: BotRouter) -> None:
        """必须能从 SDK 真实传递的 CallbackMessage 中解析出业务字段

        回归保护: SDK 的 route_message 传给 handler.process 的是
        CallbackMessage，业务数据封装在 .data 中，而非直接挂在对象上。
        旧实现直接 getattr(callback, "conversation_id") 拿到全空值，
        导致群里发消息后机器人收不到任何有效内容、也不回复。
        """
        import json

        from dingtalk_stream import CallbackMessage

        raw = {
            "specVersion": "1.0",
            "type": "CALLBACK",
            "headers": {
                "topic": "/v1.0/im/bot/messages/get",
                "contentType": "application/json",
                "messageId": "stream_msg_1",
            },
            "data": json.dumps({
                "conversationId": "cid_real_123",
                "senderId": "user_real_456",
                "senderNick": "张三",
                "msgId": "msg_real_789",
                "conversationType": "2",
                "chatbotUserId": "bot_1",
                "isInAtList": True,
                "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=abc",
                "sessionWebhookExpiredTime": 9999999999999,
                "text": {"content": " 怎么下单"},
                "msgtype": "text",
                "robotCode": "dingsh",
            }),
        }
        callback = CallbackMessage.from_dict(raw)

        parsed = router._parse_callback(callback)

        assert parsed["conversation_id"] == "cid_real_123"
        assert parsed["sender_id"] == "user_real_456"
        assert parsed["sender_nick"] == "张三"
        assert parsed["text"] == " 怎么下单"
        assert parsed["message_id"] == "msg_real_789"
        assert parsed["is_in_at_list"] is True
        assert parsed["session_webhook"].endswith("session=abc")

    def test_parse_callback_unparseable_returns_empty(self, router: BotRouter) -> None:
        """无法解析的回调应返回空字段而非抛异常"""
        callback = MagicMock(spec=["data"])
        callback.data = None

        parsed = router._parse_callback(callback)

        assert parsed["conversation_id"] == ""
        assert parsed["text"] == ""

    # ====================================================================
    # 停止
    # ====================================================================

    @pytest.mark.asyncio
    async def test_stop(self, router: BotRouter) -> None:
        """测试停止 Stream 连接"""
        router._running = True
        router._stream_client = MagicMock()
        router._stream_client.disconnect = MagicMock()

        await router.stop()

        assert router.is_running is False
        router._stream_client = None

    @pytest.mark.asyncio
    async def test_stop_without_running(self, router: BotRouter) -> None:
        """测试未运行时停止不报错"""
        router._running = False
        router._stream_client = None

        await router.stop()
        assert router.is_running is False

    @pytest.mark.asyncio
    async def test_stop_client_without_disconnect(self, router: BotRouter) -> None:
        """测试客户端没有 disconnect 方法"""
        router._running = True
        router._stream_client = MagicMock(spec=[])  # 没有 disconnect

        await router.stop()
        assert router.is_running is False

    # ====================================================================
    # is_running
    # ====================================================================

    def test_is_running_initially_false(self, router: BotRouter) -> None:
        """测试初始状态 is_running 为 False"""
        assert router.is_running is False

    def test_is_running_after_set(self, router: BotRouter) -> None:
        """测试设置 _running 后 is_running 变化"""
        router._running = True
        assert router.is_running is True

    def test_parse_richtext_message(self, router: BotRouter) -> None:
        """必须能解析 richText（富文本）消息

        回归保护: 钉钉在 @机器人 时常发送 msgtype=richText 而非 text，
        此时 chat.text 为空，文本分散在 rich_text_content.rich_text_list。
        旧实现只取 chat.text，导致收到消息但 text=''，handler 直接返回不回复。
        """
        import json

        from dingtalk_stream import CallbackMessage

        raw = {
            "specVersion": "1.0",
            "type": "CALLBACK",
            "headers": {
                "topic": "/v1.0/im/bot/messages/get",
                "contentType": "application/json",
                "messageId": "m_rich",
            },
            "data": json.dumps({
                "conversationId": "cid_rich",
                "senderId": "$:LWCP_v1:$abc",
                "senderStaffId": "01415465",
                "senderNick": "谢川东",
                "msgId": "msg_rich",
                "conversationType": "2",
                "isInAtList": True,
                "sessionWebhook": "https://x/sendBySession?s=1",
                "msgtype": "richText",
                "content": {"richText": [
                    {"text": "@机器人 "},
                    {"text": "怎么下单"},
                ]},
            }),
        }
        callback = CallbackMessage.from_dict(raw)

        parsed = router._parse_callback(callback)

        assert parsed["text"].strip() == "@机器人  怎么下单"
        assert "怎么下单" in parsed["text"]
        assert parsed["sender_staff_id"] == "01415465"
        assert parsed["is_in_at_list"] is True

    def test_richtext_text_stripped_to_question(self, router: BotRouter) -> None:
        """富文本解析出的文本应能被提取为有效问题

        端到端保证: richText → 文本 → 问题提取，不出现"收到消息但不回复"。
        """
        from unittest.mock import MagicMock

        from src.bot.handler import BotHandler

        handler = BotHandler(
            qa_service=MagicMock(), sender=MagicMock(), session_manager=MagicMock()
        )

        question = handler._extract_question("@机器人  怎么下单")

        assert question == "怎么下单"


class TestBackgroundQueue:
    """后台处理队列：收到即 ack、业务异步处理、按会话串行。"""

    @pytest.fixture
    def handler(self) -> MagicMock:
        h = MagicMock(spec=BotHandler)
        h.on_message = AsyncMock()
        return h

    @pytest.fixture
    def router(self, handler: MagicMock) -> BotRouter:
        client = MagicMock(spec=DingTalkClient)
        client.app_key = "k"
        client.app_secret = "s"
        return BotRouter(handler=handler, client=client)

    def _msg(self, mid="m1", conv="c1", sender="u1", text="怎么下单") -> dict:
        return {
            "conversation_id": conv, "sender_id": sender,
            "text": text, "message_id": mid, "image_codes": [],
        }

    @pytest.mark.asyncio
    async def test_submit_runs_handler_async(self, router: BotRouter, handler: MagicMock) -> None:
        """入队的消息会被后台 worker 处理"""
        router._running = True
        router._start_workers()
        try:
            router._submit(self._msg())
            # call_soon_threadsafe 需让出一次循环才真正入队
            await asyncio.sleep(0.05)
            await router._queue.join()
            handler.on_message.assert_awaited_once()
            assert handler.on_message.call_args[0][0]["message_id"] == "m1"
        finally:
            await router._stop_workers()

    @pytest.mark.asyncio
    async def test_empty_message_dropped(self, router: BotRouter, handler: MagicMock) -> None:
        """无文本且无图片的消息不占队列、不处理"""
        router._running = True
        router._start_workers()
        try:
            router._submit({"conversation_id": "c", "text": "", "image_codes": []})
            assert router._queue.empty()
            handler.on_message.assert_not_awaited()
        finally:
            await router._stop_workers()

    @pytest.mark.asyncio
    async def test_handler_error_does_not_break_worker(
        self, router: BotRouter, handler: MagicMock
    ) -> None:
        """单条消息处理抛错，worker 继续处理后续消息"""
        handler.on_message = AsyncMock(side_effect=[RuntimeError("boom"), None])
        router._running = True
        router._start_workers()
        try:
            router._submit(self._msg(mid="m1"))
            router._submit(self._msg(mid="m2"))
            await asyncio.sleep(0.05)
            await router._queue.join()
            assert handler.on_message.await_count == 2
        finally:
            await router._stop_workers()

    @pytest.mark.asyncio
    async def test_same_session_serialized(
        self, router: BotRouter, handler: MagicMock
    ) -> None:
        """同一会话的消息按提交顺序串行处理（不交叉）"""
        order: list[str] = []
        active = {"n": 0, "max": 0}

        async def fake(msg):
            active["n"] += 1
            active["max"] = max(active["max"], active["n"])
            await asyncio.sleep(0.01)
            order.append(msg["message_id"])
            active["n"] -= 1

        handler.on_message = AsyncMock(side_effect=fake)
        router._running = True
        router._start_workers()
        try:
            for i in range(3):
                router._submit(self._msg(mid=f"m{i}"))
            await asyncio.sleep(0.05)
            await router._queue.join()
            assert order == ["m0", "m1", "m2"]
            assert active["max"] == 1  # 同会话内不并发
        finally:
            await router._stop_workers()

    @pytest.mark.asyncio
    async def test_stop_workers_idempotent(self, router: BotRouter) -> None:
        """重复停止不报错"""
        router._running = True
        router._start_workers()
        await router._stop_workers()
        await router._stop_workers()
        assert router._queue is None


class TestExtractImageCodes:
    """图片 downloadCode 提取"""

    def test_picture_message(self) -> None:
        from src.bot.router import BotRouter

        class Img:
            download_code = "code-1"

        class Chat:
            image_content = Img()
            rich_text_content = None

        assert BotRouter._extract_image_codes(Chat()) == ["code-1"]

    def test_rich_text_message(self) -> None:
        from src.bot.router import BotRouter

        class Rich:
            rich_text_list = [
                {"text": "看这个"},
                {"downloadCode": "code-a"},
                {"downloadCode": "code-b"},
            ]

        class Chat:
            image_content = None
            rich_text_content = Rich()

        assert BotRouter._extract_image_codes(Chat()) == ["code-a", "code-b"]

    def test_combine_and_dedup(self) -> None:
        from src.bot.router import BotRouter

        class Img:
            download_code = "code-a"

        class Rich:
            rich_text_list = [{"downloadCode": "code-a"}, {"downloadCode": "code-c"}]

        class Chat:
            image_content = Img()
            rich_text_content = Rich()

        assert BotRouter._extract_image_codes(Chat()) == ["code-a", "code-c"]

    def test_no_image(self) -> None:
        from src.bot.router import BotRouter

        class Chat:
            image_content = None
            rich_text_content = None

        assert BotRouter._extract_image_codes(Chat()) == []


class TestCardCallback:
    """卡片按钮回调解析与落库。"""

    @pytest.fixture
    def router(self):
        handler = MagicMock(spec=BotHandler)
        handler.qa_service = MagicMock()
        handler.qa_service.question_repo = MagicMock()
        handler.qa_service.question_repo.set_feedback = MagicMock(return_value=True)
        return BotRouter(handler=handler)

    @staticmethod
    def _callback(content: dict):
        import json
        from types import SimpleNamespace

        cb = SimpleNamespace()
        cb.data = {
            "outTrackId": "track-1",
            "userId": "u1",
            "content": json.dumps(content),
        }
        return cb

    def test_parse_params_action_id(self, router):
        cb = self._callback({"params": {"actionId": "feedback_resolved:rec-1"}})
        payload = router._parse_card_callback(cb)
        assert payload["feedback"] == "resolved"
        assert payload["record_id"] == "rec-1"
        assert payload["user_id"] == "u1"

    def test_parse_flat_action_id(self, router):
        cb = self._callback({"actionId": "feedback_useless:rec-2"})
        payload = router._parse_card_callback(cb)
        assert payload["feedback"] == "useless"
        assert payload["record_id"] == "rec-2"

    def test_parse_non_feedback_ignored(self, router):
        cb = self._callback({"actionId": "some_other_button:xxx"})
        assert router._parse_card_callback(cb) is None

    def test_parse_real_dingtalk_structure(self, router):
        """钉钉真实回调：按钮 id 在 cardPrivateData.params.id（2026-12-04 实测）"""
        cb = self._callback({
            "cardPrivateData": {
                "actionIds": ["single_button_node_ocljy2j7wg2"],
                "params": {"id": "feedback_useless:rec-real", "text": "❌ 未解决"},
            }
        })
        payload = router._parse_card_callback(cb)
        assert payload["feedback"] == "useless"
        assert payload["record_id"] == "rec-real"

    def test_parse_real_structure_resolved(self, router):
        cb = self._callback({
            "cardPrivateData": {
                "actionIds": ["node"],
                "params": {"id": "feedback_resolved:rec-9", "text": "✅ 已解决"},
            }
        })
        assert router._parse_card_callback(cb)["feedback"] == "resolved"

    def test_parse_falls_back_to_value_field(self, router):
        """content 缺失时回退 value 里的同结构 JSON"""
        import json
        from types import SimpleNamespace

        content = {"cardPrivateData": {"params": {"id": "feedback_resolved:rec-v"}}}
        cb = SimpleNamespace()
        cb.data = {
            "outTrackId": "t", "userId": "u1",
            "content": "{}",
            "value": json.dumps(content),
        }
        payload = router._parse_card_callback(cb)
        assert payload["record_id"] == "rec-v"
        assert payload["feedback"] == "resolved"

    def test_parse_missing_action(self, router):
        cb = self._callback({"foo": "bar"})
        assert router._parse_card_callback(cb) is None

    @pytest.mark.asyncio
    async def test_handle_feedback_writes_repo(self, router):
        await router._handle_card_feedback(
            {"feedback": "resolved", "record_id": "rec-9", "user_id": "u1"}
        )
        router.handler.qa_service.question_repo.set_feedback.assert_called_once_with(
            "rec-9", "resolved", ""
        )

    @pytest.mark.asyncio
    async def test_handle_useless_without_reason_shows_reasons(self, router):
        """点「没解决」未带原因：只展开原因选择，不落库"""
        router.handler.card_client = MagicMock()
        router.handler.card_client.show_reasons = AsyncMock()
        await router._handle_card_feedback(
            {"feedback": "useless", "record_id": "rec-9",
             "user_id": "u1", "out_track_id": "t1"}
        )
        router.handler.qa_service.question_repo.set_feedback.assert_not_called()
        router.handler.card_client.show_reasons.assert_awaited_once_with(
            "t1", "", record_id="rec-9"
        )

    @pytest.mark.asyncio
    async def test_handle_useless_with_reason_writes_repo(self, router):
        """选了原因：落库 useless + reason"""
        router.handler.card_client = MagicMock()
        router.handler.card_client.mark_submitted = AsyncMock()
        await router._handle_card_feedback(
            {"feedback": "useless", "record_id": "rec-9",
             "reason": "内容不匹配", "out_track_id": "t1"}
        )
        router.handler.qa_service.question_repo.set_feedback.assert_called_once_with(
            "rec-9", "useless", "内容不匹配"
        )
        # 回调不带正文，必须把 record_id 传下去让卡片客户端回库重建
        router.handler.card_client.mark_submitted.assert_awaited_once_with(
            "t1", "", "useless", "内容不匹配", record_id="rec-9",
        )

    def test_submit_without_loop_drops(self, router):
        """主循环未就绪时不崩溃、只丢日志"""
        router._loop = None
        router._submit_card_feedback({"feedback": "resolved", "record_id": "r"})

    def test_parse_a2ui_action_context(self, router):
        """A2UI：a2uiEvent.action.context 带 kind/record_id"""
        from types import SimpleNamespace
        import json
        cb = SimpleNamespace()
        cb.data = {
            "outTrackId": "track-x", "userId": "u1",
            "content": json.dumps({
                "a2uiEvent": {"action": {"context": {"kind": "resolved", "record_id": "r1"}}},
                "outTrackId": "track-x",
            }),
        }
        payload = router._parse_card_callback(cb)
        assert payload["feedback"] == "resolved"
        assert payload["record_id"] == "r1"
        assert payload["out_track_id"] == "track-x"

    def test_parse_a2ui_bizcontext_fallback(self, router):
        """A2UI：按钮 context 为空时回退 bizContext"""
        from types import SimpleNamespace
        import json
        cb = SimpleNamespace()
        cb.data = {
            "content": json.dumps({
                "a2uiEvent": {"action": {"context": {}}},
                "bizContext": {"kind": "useless", "record_id": "r2"},
            }),
        }
        payload = router._parse_card_callback(cb)
        assert payload["feedback"] == "useless"
        assert payload["record_id"] == "r2"

    def test_parse_a2ui_empty_context_ignored(self, router):
        """A2UI 实测：context 与 bizContext 都空 → 返回 None（不误判）"""
        from types import SimpleNamespace
        import json
        cb = SimpleNamespace()
        cb.data = {"content": json.dumps({
            "a2uiEvent": {"action": {"context": {}}}, "bizContext": {},
        })}
        assert router._parse_card_callback(cb) is None

    def test_parse_a2ui_outtrack_from_outer_data(self, router):
        """A2UI content 不含 outTrackId 时，从外层 data 取卡片实例 ID"""
        import json
        from types import SimpleNamespace
        cb = SimpleNamespace()
        cb.data = {
            "outTrackId": "track-outer",
            "userId": "u1",
            "content": json.dumps({
                "a2uiEvent": {"action": {"context": {"kind": "useless", "record_id": "r9"}}},
            }),
        }
        payload = router._parse_card_callback(cb)
        assert payload["out_track_id"] == "track-outer"
        assert payload["record_id"] == "r9"

    @pytest.mark.asyncio
    async def test_handle_reason_select_highlights_only(self, router):
        """stage=select：只重绘高亮，不落库"""
        router.handler.card_client = MagicMock()
        router.handler.card_client.show_reasons = AsyncMock()
        await router._handle_card_feedback(
            {"feedback": "useless", "record_id": "rec-9", "reason": "内容不匹配",
             "stage": "select", "out_track_id": "t1"}
        )
        router.handler.qa_service.question_repo.set_feedback.assert_not_called()
        router.handler.card_client.show_reasons.assert_awaited_once_with(
            "t1", "", record_id="rec-9", selected="内容不匹配"
        )

    @pytest.mark.asyncio
    async def test_handle_reason_submit_writes_repo(self, router):
        """stage=submit：带原因落库并提交"""
        router.handler.card_client = MagicMock()
        router.handler.card_client.mark_submitted = AsyncMock()
        await router._handle_card_feedback(
            {"feedback": "useless", "record_id": "rec-9", "reason": "内容不完整",
             "stage": "submit", "out_track_id": "t1"}
        )
        router.handler.qa_service.question_repo.set_feedback.assert_called_once_with(
            "rec-9", "useless", "内容不完整"
        )
        router.handler.card_client.mark_submitted.assert_awaited_once_with(
            "t1", "", "useless", "内容不完整", record_id="rec-9",
        )

"""Stream 连接管理模块。

本模块负责管理钉钉 Stream 模式 WebSocket 长连接的初始化和生命周期，
包括初始化 dingtalk-stream 客户端、注册消息回调、自动重连机制。

主要类:
- BotRouter: Stream 连接管理器，编排 Stream 连接的建立和维护

典型用法:
    >>> from src.bot.router import BotRouter
    >>> from src.bot.handler import BotHandler
    >>> router = BotRouter(handler=handler)
    >>> await router.start()  # 启动 Stream 连接
"""

import asyncio
import os
from typing import Any

from loguru import logger

from src.bot.handler import BotHandler
from src.config import settings
from src.domain.exceptions import DingTalkAPIError
from src.infrastructure.external.dingtalk_client import DingTalkClient


class BotRouter:
    """
    Stream 连接管理器。

    负责管理钉钉 Stream 模式的 WebSocket 长连接:
    - 初始化 dingtalk-stream 客户端
    - 注册消息回调到 BotHandler
    - 自动重连机制（断线后指数退避重连）
    - 优雅关闭

    Attributes:
        handler: 消息处理器实例
        client: 钉钉 API 客户端
        max_reconnect_attempts: 最大重连次数（0 表示无限重试）
        base_reconnect_delay: 基础重连延迟（秒）

    Example:
        >>> router = BotRouter(handler=handler, client=client)
        >>> await router.start()
    """

    def __init__(
        self,
        handler: BotHandler,
        client: DingTalkClient | None = None,
        max_reconnect_attempts: int = 0,
        base_reconnect_delay: float = 5.0,
    ):
        """
        初始化 Stream 连接管理器。

        Args:
            handler: BotHandler 实例
            client: DingTalkClient 实例，默认自动创建
            max_reconnect_attempts: 最大重连次数，0 表示无限重试
            base_reconnect_delay: 基础重连延迟（秒），实际延迟会指数增长
        """
        self.handler = handler
        self.client = client or DingTalkClient()
        self.max_reconnect_attempts = max_reconnect_attempts
        self.base_reconnect_delay = base_reconnect_delay

        self._running = False
        self._stream_client: Any = None
        self._reconnect_count = 0

        # 后台处理队列：回调收到即 ack，业务处理异步执行，避免 LLM 慢导致重投。
        # 用「按会话串行」保证同一会话的追问顺序不乱。
        self._queue: asyncio.Queue[dict[str, Any]] | None = None
        self._worker_tasks: list[asyncio.Task] = []
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

        logger.info(
            "BotRouter 初始化 | max_reconnect={} | base_delay={}s",
            max_reconnect_attempts if max_reconnect_attempts > 0 else "无限",
            base_reconnect_delay,
        )

    async def start(self) -> None:
        """
        启动 Stream 连接。

        初始化 dingtalk-stream 客户端并建立 WebSocket 长连接。
        如果连接断开，自动重连（支持指数退避）。

        Raises:
            DingTalkAPIError: dingtalk-stream 未安装或配置错误
        """
        # 校验配置
        if not self.client.app_key or not self.client.app_secret:
            raise DingTalkAPIError(
                "钉钉应用凭证未配置，请设置 DINGTALK_APP_KEY 和 DINGTALK_APP_SECRET"
            )

        # 导入 dingtalk-stream SDK
        try:
            from dingtalk_stream import (
                AckMessage,
                ChatbotHandler,
                ChatbotMessage,
                Credential,
                DingTalkStreamClient,
            )
        except ImportError:
            logger.error("请先安装 dingtalk-stream: uv pip install dingtalk-stream")
            raise DingTalkAPIError("dingtalk-stream SDK 未安装")

        self._running = True

        # 创建自定义 Stream 消息处理器
        router_ref = self

        class StreamMessageHandler(ChatbotHandler):
            """内部 Stream 消息处理器，转发消息到 BotHandler"""

            def __init__(self):
                super().__init__()

            async def process(self, callback):
                """
                Stream 回调入口。

                注意: SDK 的 route_message 传进来的是 CallbackMessage，
                业务字段（conversationId/senderId/text 等）封装在其 data 中，
                需用 ChatbotMessage.from_dict(callback.data) 解析。

                收到即入队并 ack：业务处理放到后台 worker，避免 LLM 回答慢
                导致 SDK 迟迟不 ack、平台重投消息（重复作答）。
                解析失败或无有效内容时也直接 ack，不阻塞连接。
                """
                try:
                    message_data = router_ref._parse_callback(callback)
                    router_ref._submit(message_data)
                except Exception as e:
                    logger.exception(
                        "Stream 消息入队异常 | error={} | msg_id={}",
                        str(e),
                        getattr(getattr(callback, "headers", None), "message_id", "N/A"),
                    )
                # 无论处理成功与否都立即 ACK 避免钉钉重试
                return AckMessage.STATUS_OK, "OK"

        # 配置 credential 和 handler
        credential = Credential(self.client.app_key, self.client.app_secret)
        stream_handler = StreamMessageHandler()

        # 创建 Stream 客户端
        self._stream_client = DingTalkStreamClient(credential)
        self._stream_client.register_callback_handler(
            ChatbotMessage.TOPIC,
            stream_handler,
        )

        logger.info("🚀 启动钉钉 Stream 连接...")

        # 先起后台 worker，再建立连接
        self._start_workers()

        # 启动连接（带重连机制）
        await self._start_with_reconnect()

    # ── 后台处理队列 ────────────────────────────────────
    def _start_workers(self) -> None:
        """创建队列与后台 worker（按会话串行的并发处理）。"""
        if self._worker_tasks:
            return
        # 记录主事件循环：SDK 的 start_forever 在独立线程跑，回调不在本循环，
        # 投递消息必须走 call_soon_threadsafe，否则跨线程操作 Queue 不安全。
        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue(maxsize=settings.BOT_QUEUE_SIZE)
        for i in range(max(settings.BOT_WORKERS, 1)):
            task = asyncio.create_task(self._worker_loop(i))
            self._worker_tasks.append(task)
        logger.info(
            "后台处理队列已启动 | workers={} | queue_size={}",
            len(self._worker_tasks), settings.BOT_QUEUE_SIZE,
        )

    def _submit(self, message_data: dict[str, Any]) -> None:
        """
        把消息放入后台队列（线程安全，不阻塞回调）。

        无有效内容的消息直接丢弃（不占队列），队列满时丢弃并告警——
        丢弃优于阻塞回调导致 SDK 无法 ack。

        Args:
            message_data: 解析后的消息数据
        """
        if not message_data or (
            not message_data.get("text") and not message_data.get("image_codes")
        ):
            return
        if self._queue is None:
            # worker 未启动（如单测直接调用 process），异步兜底处理
            logger.warning("后台队列未启动，退回异步兜底处理")
            asyncio.create_task(self.handler.on_message(message_data))
            return

        self._loop.call_soon_threadsafe(self._enqueue, message_data)

    def _enqueue(self, message_data: dict[str, Any]) -> None:
        """在主事件循环内真正入队（被 call_soon_threadsafe 调用）。"""
        if self._queue is None:
            return
        try:
            self._queue.put_nowait(message_data)
        except asyncio.QueueFull:
            logger.error(
                "处理队列已满，丢弃消息 | queue_size={} | msg_id={}",
                settings.BOT_QUEUE_SIZE,
                str(message_data.get("message_id", ""))[:20],
            )

    async def _worker_loop(self, worker_id: int) -> None:
        """从队列取消息，按会话加锁串行处理。"""
        while self._running and self._queue is not None:
            try:
                message_data = await self._queue.get()
            except asyncio.CancelledError:
                break
            try:
                await self._handle_one(message_data)
            except Exception as e:
                logger.exception(
                    "后台处理消息异常 | worker={} | error={}",
                    worker_id, str(e),
                )
            finally:
                self._queue.task_done()

    async def _handle_one(self, message_data: dict[str, Any]) -> None:
        """
        处理单条消息，同一会话按顺序串行（避免追问交叉）。

        Args:
            message_data: 消息数据
        """
        key = self._session_lock_key(message_data)
        lock = self._session_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[key] = lock
        async with lock:
            await self.handler.on_message(message_data)
        # 锁在队列空闲时清理，避免无限增长
        if not lock.locked() and len(self._session_locks) > 2000:
            self._session_locks.pop(key, None)

    @staticmethod
    def _session_lock_key(message_data: dict[str, Any]) -> str:
        """会话串行键：群 + 发送人（群聊按人隔离，与 handler 会话键一致）。"""
        conv = message_data.get("conversation_id", "")
        sender = message_data.get("sender_id", "")
        return f"{conv}:{sender}" if sender else conv

    async def _stop_workers(self) -> None:
        """停止后台 worker 并排空队列引用。"""
        for task in self._worker_tasks:
            task.cancel()
        if self._worker_tasks:
            await asyncio.gather(*self._worker_tasks, return_exceptions=True)
        self._worker_tasks.clear()
        self._queue = None
        self._session_locks.clear()
        logger.info("后台处理队列已停止")

    async def _start_with_reconnect(self) -> None:
        """
        带自动重连的 Stream 连接启动。

        使用指数退避策略: 延迟 = base_delay * 2^reconnect_count，
        最大不超过 300 秒（5 分钟）。

        注意: dingtalk-stream SDK 内部用 requests/websockets，会读取
        HTTP_PROXY/HTTPS_PROXY 环境变量。桌面端注入的代理端口在重启后会变化，
        导致旧进程连死端口而静默失联。这里在连接期间临时清除代理变量，
        强制 SDK 直连钉钉（国内服务，无需代理）。
        """
        # 临时清除代理环境变量（仅影响本进程内 SDK 的 requests 调用）
        proxy_vars = (
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
            "http_proxy", "https_proxy", "all_proxy",
        )
        saved_proxies = {k: os.environ.pop(k, None) for k in proxy_vars}
        removed = [k for k, v in saved_proxies.items() if v]
        if removed:
            logger.info("Stream 连接期间禁用代理 | vars={}", removed)

        try:
            await self._reconnect_loop()
        finally:
            # 恢复原有环境变量，避免影响其他组件
            for k, v in saved_proxies.items():
                if v is not None:
                    os.environ[k] = v

    async def _reconnect_loop(self) -> None:
        """
        实际的 Stream 重连循环。

        直接在**当前事件循环**运行 SDK 的 async start()，而不是
        start_forever（它内部 asyncio.run() 会另起一个事件循环，导致
        主循环/Redis 客户端/SQLite 连接被跨 loop 使用，停机也杀不掉）。
        start() 在连接断开后返回，由本循环负责退避重连。
        """
        while self._running:
            try:
                logger.info(
                    "建立 Stream 连接 | attempt={}",
                    self._reconnect_count + 1,
                )

                # SDK 的 start() 是协程，直接 await；连接关闭时它正常返回
                await self._stream_client.start()

                if not self._running:
                    break

                logger.warning("Stream 连接断开")

            except asyncio.CancelledError:
                logger.info("Stream 连接任务被取消")
                break
            except Exception as e:
                if not self._running:
                    break

                logger.error(
                    "Stream 连接异常 | error={} | reconnect_count={}",
                    str(e),
                    self._reconnect_count,
                )

            # 检查是否超过最大重连次数
            self._reconnect_count += 1
            if (
                self.max_reconnect_attempts > 0
                and self._reconnect_count > self.max_reconnect_attempts
            ):
                logger.error(
                    "超过最大重连次数 | max={}",
                    self.max_reconnect_attempts,
                )
                self._running = False
                break

            # 指数退避
            delay = min(
                self.base_reconnect_delay * (2 ** (self._reconnect_count - 1)),
                300.0,
            )
            logger.info(
                "等待重连 | delay={:.1f}s | attempt={}",
                delay,
                self._reconnect_count,
            )
            await asyncio.sleep(delay)

    async def stop(self) -> None:
        """
        优雅关闭 Stream 连接与后台 worker。
        """
        logger.info("正在关闭 Stream 连接...")
        self._running = False

        # 停止后台 worker
        await self._stop_workers()

        # 尝试关闭 stream client
        if self._stream_client is not None:
            try:
                # dingtalk-stream 的 client 可能没有显式的 close 方法
                if hasattr(self._stream_client, "disconnect"):
                    self._stream_client.disconnect()
                elif hasattr(self._stream_client, "close"):
                    self._stream_client.close()
            except Exception as e:
                logger.warning("关闭 Stream 客户端异常 | error={}", str(e))

        self._stream_client = None
        logger.info("Stream 连接已关闭")

    @property
    def is_running(self) -> bool:
        """
        检查 Stream 连接是否正在运行。

        Returns:
            True 表示运行中
        """
        return self._running

    def _parse_callback(self, callback: Any) -> dict[str, Any]:
        """
        解析 Stream 回调消息为统一的消息数据字典。

        SDK 传给 process() 的是 CallbackMessage，其业务字段在 .data 中，
        需要先用 ChatbotMessage.from_dict() 转换，才能拿到
        conversationId / senderId / text 等字段。

        Args:
            callback: dingtalk-stream 的 CallbackMessage

        Returns:
            标准化的消息数据字典
        """
        # 将 CallbackMessage 转成 ChatbotMessage（业务消息）
        chat = self._to_chatbot_message(callback)
        if chat is None:
            logger.warning(
                "无法从回调中解析 ChatbotMessage | type={}",
                type(callback).__name__,
            )
            return self._empty_message()

        # 提取文本内容
        # 钉钉在 @机器人 时可能发送 richText（富文本）而非 text，此时
        # chat.text 为空，文本分散在 rich_text_content.rich_text_list 中。
        # SDK 的 get_text_list() 已统一处理两种类型。
        text_content = ""
        try:
            text_parts = chat.get_text_list() or []
            text_content = " ".join(p for p in text_parts if p)
        except Exception as e:
            logger.warning("get_text_list 失败，回退到 text 字段 | error={}", str(e))
            text_obj = getattr(chat, "text", None)
            if text_obj is not None:
                text_content = (
                    text_obj.content if hasattr(text_obj, "content") else str(text_obj)
                )

        # 文本为空时记录消息类型，便于排查非文本消息（图片/富文本等）
        if not text_content:
            logger.warning(
                "消息文本为空 | msgtype={} | 有rich_text={} | 有image={}",
                getattr(chat, "message_type", "?"),
                bool(getattr(chat, "rich_text_content", None)),
                bool(getattr(chat, "image_content", None)),
            )

        message_data = {
            "conversation_id": getattr(chat, "conversation_id", "") or "",
            # sender_id 是钉钉的加密 openId（形如 $:LWCP_v1:$...），仅用于
            # 会话追踪与限流，不能用于 @。@ 必须使用真实 userId。
            "sender_id": getattr(chat, "sender_id", "") or "",
            # sender_staff_id 才是企业内的真实 userId（staffId），用于 @用户。
            # 部分场景可能缺失，此时回退为空串（不 @，避免出现加密串）。
            "sender_staff_id": getattr(chat, "sender_staff_id", "") or "",
            "sender_nick": getattr(chat, "sender_nick", "") or "",
            "text": text_content,
            "message_id": getattr(chat, "message_id", "") or "",
            "conversation_type": getattr(chat, "conversation_type", "") or "",
            "chatbot_user_id": getattr(chat, "chatbot_user_id", "") or "",
            "session_webhook": getattr(chat, "session_webhook", "") or "",
            "session_webhook_expired_time": getattr(
                chat, "session_webhook_expired_time", 0
            ),
            # is_in_at_list 用于判断消息是否 @ 了机器人；
            # 部分钉钉版本可能缺失该字段，此时为 None，由 handler 决定不拦截。
            "is_in_at_list": getattr(chat, "is_in_at_list", None),
            # at_users：消息中 @ 的所有人，每项含真实 staffId，供值班登记使用。
            "at_users": [
                {
                    "staff_id": getattr(u, "staff_id", "") or "",
                    "nick": getattr(u, "extensions", {}).get("nick", "") or "",
                    "dingtalk_id": getattr(u, "dingtalk_id", "") or "",
                }
                for u in (getattr(chat, "at_users", None) or [])
            ],
            "is_admin": getattr(chat, "is_admin", None),
            # image_codes：用户随消息发送的图片 downloadCode，供截图识别。
            # 纯图片消息、或富文本里夹带的图片都会收集到这里。
            "image_codes": self._extract_image_codes(chat),
        }

        logger.debug(
            "解析 Stream 回调 | conversation={} | sender={} | text_len={} | at={}",
            message_data["conversation_id"][:20] if message_data["conversation_id"] else "N/A",
            message_data["sender_nick"],
            len(message_data["text"]),
            message_data["is_in_at_list"],
        )

        return message_data

    @staticmethod
    def _extract_image_codes(chat: Any) -> list[str]:
        """
        从消息中提取图片 downloadCode 列表。

        支持两种形态:
        - picture: image_content.download_code
        - richText: rich_text_content.rich_text_list 中带 downloadCode 的项

        Args:
            chat: ChatbotMessage 实例

        Returns:
            downloadCode 列表（去空、去重，保持出现顺序）
        """
        codes: list[str] = []

        image_content = getattr(chat, "image_content", None)
        if image_content is not None:
            code = getattr(image_content, "download_code", None)
            if code:
                codes.append(code)

        rich = getattr(chat, "rich_text_content", None)
        if rich is not None:
            for item in getattr(rich, "rich_text_list", None) or []:
                if isinstance(item, dict) and item.get("downloadCode"):
                    codes.append(item["downloadCode"])

        # 去重并保序
        seen: set[str] = set()
        result: list[str] = []
        for code in codes:
            if code and code not in seen:
                seen.add(code)
                result.append(code)
        return result

    @staticmethod
    def _to_chatbot_message(callback: Any) -> Any:
        """
        将回调对象转换为 ChatbotMessage。

        Stream SDK 的 route_message 传给 handler 的是 CallbackMessage，
        业务数据在 .data 字典中。若传入的已经是 ChatbotMessage（例如单测直接
        构造），则原样返回。

        Args:
            callback: CallbackMessage 或 ChatbotMessage

        Returns:
            ChatbotMessage 实例；无法解析时返回 None
        """
        from dingtalk_stream import ChatbotMessage

        # 已经是 ChatbotMessage（含 conversation_id 属性）
        if hasattr(callback, "conversation_id"):
            return callback

        # CallbackMessage：业务数据在 .data
        data = getattr(callback, "data", None)
        if isinstance(data, dict):
            try:
                return ChatbotMessage.from_dict(data)
            except Exception as e:
                logger.error("ChatbotMessage.from_dict 失败 | error={}", str(e))
                return None

        return None

    @staticmethod
    def _empty_message() -> dict[str, Any]:
        """返回空的消息数据字典（解析失败时兜底）"""
        return {
            "conversation_id": "",
            "sender_id": "",
            "sender_staff_id": "",
            "sender_nick": "",
            "text": "",
            "message_id": "",
            "conversation_type": "",
            "chatbot_user_id": "",
            "session_webhook": "",
            "session_webhook_expired_time": 0,
            "is_in_at_list": None,
            "at_users": [],
            "is_admin": None,
            "image_codes": [],
        }

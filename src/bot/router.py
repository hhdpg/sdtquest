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
import threading
from typing import Any

from loguru import logger

from src.bot.handler import BotHandler
from src.config import settings
from src.domain.exceptions import DingTalkAPIError
from src.infrastructure.external.dingtalk_client import DingTalkClient
from src.shared.metrics import inc


def _load_json_maybe(value: Any) -> Any:
    """字符串则尝试 JSON 解析，其他原样返回。"""
    if isinstance(value, str):
        try:
            import json as _json

            return _json.loads(value)
        except Exception:
            return None
    return value


def _json_compact(obj: Any) -> str:
    """紧凑 JSON（中文不转义），用于日志。"""
    import json as _json

    try:
        return _json.dumps(obj, ensure_ascii=False)
    except Exception:
        return str(obj)


class RouterCardPayload:
    """卡片按钮回调负载解析（纯函数，便于测试）。"""

    @staticmethod
    def extract_a2ui_action(content: dict[str, Any]) -> dict[str, Any] | None:
        """
        解析 A2UI 卡片按钮回调。

        A2UI 回调结构（推测 + 兼容多路）：
            content = {
                "a2uiEvent": {"action": {"context": {"kind":..,"record_id":..}}},
                "bizContext": {...},
                "outTrackId": "..."
            }
        按钮的 event.context 已实测可能为空，因此同时兼容：
        - a2uiEvent.action.context（按钮自己的 context）
        - content.bizContext（投放时 bizContext，卡片级固定信息）
        - content.eventName / action.name（若服务器带按钮名）

        Args:
            content: 回调 content 字典

        Returns:
            {"feedback","record_id","user_id","out_track_id"}；不匹配返回 None
        """
        if not isinstance(content, dict):
            return None
        contexts: list[dict[str, Any]] = []
        a2ui = content.get("a2uiEvent")
        if isinstance(a2ui, dict):
            action = a2ui.get("action")
            if isinstance(action, dict) and isinstance(action.get("context"), dict):
                contexts.append(action["context"])
        if isinstance(content.get("bizContext"), dict):
            contexts.append(content["bizContext"])
        for ctx in contexts:
            kind = str(ctx.get("kind") or "")
            record_id = str(ctx.get("record_id") or ctx.get("recordId") or "")
            if kind in ("resolved", "useless") and record_id:
                return {
                    "feedback": kind,
                    "record_id": record_id,
                    "reason": str(ctx.get("reason") or ""),
                    "stage": str(ctx.get("stage") or ""),
                    "user_id": str(content.get("userId") or ""),
                    "out_track_id": str(content.get("outTrackId") or ""),
                }
        return None

    @staticmethod
    def extract_button_id(content: dict[str, Any]) -> str | None:
        """
        从卡片回调 content 中取出按钮自定义 id。

        兼容三种结构（按优先级）：
        1. 真实结构：``cardPrivateData.params.id``（2026-12-04 实测）
        2. ``params.actionId`` / 扁平 ``actionId``（早期假定）
        3. ``cardPrivateData.actionIds`` 首项（按钮节点 id，非业务 id，
           仅在无 params 时兜底，通常不含记录 id）

        Args:
            content: 回调 content 字典

        Returns:
            按钮 id 字符串；取不到返回 None
        """
        if not isinstance(content, dict):
            return None
        private = content.get("cardPrivateData")
        if isinstance(private, dict):
            params = private.get("params")
            if isinstance(params, dict):
                for key in ("id", "actionId"):
                    val = params.get(key)
                    if val:
                        return str(val)
        params = content.get("params")
        if isinstance(params, dict):
            for key in ("id", "actionId"):
                val = params.get(key)
                if val:
                    return str(val)
        for key in ("actionId", "actionIds"):
            val = content.get(key)
            if isinstance(val, str) and val:
                return val
            if isinstance(val, list) and val:
                return str(val[0])
        return None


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
        self._conn_thread: threading.Thread | None = None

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

        # 卡片按钮回调：👍/👎 点击后回填对应问答记录。
        # 回调内容在 SDK 守护线程解析，业务落库经 call_soon_threadsafe 回主循环。
        try:
            from dingtalk_stream import Card_Callback_Router_Topic, CallbackHandler

            router_ref = self

            class CardCallbackHandler(CallbackHandler):
                """互动卡片按钮回调处理器。"""

                async def process(self, callback):
                    try:
                        payload = router_ref._parse_card_callback(callback)
                        if payload is not None:
                            router_ref._submit_card_feedback(payload)
                    except Exception as e:
                        logger.exception("卡片回调处理异常 | error={}", str(e))
                    return AckMessage.STATUS_OK, "OK"

            self._stream_client.register_callback_handler(
                Card_Callback_Router_Topic,
                CardCallbackHandler(),
            )
            logger.info("卡片回调处理器已注册 | topic={}", Card_Callback_Router_Topic)
        except Exception as e:
            logger.warning("卡片回调注册失败（不影响文本问答） | error={}", str(e))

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
        if self._queue is None or self._loop is None:
            # 队列未启动或已停止（启动前/关闭中）。回调运行在 SDK 守护线程，
            # 这里不能 create_task（会跑在错误的事件循环）；直接丢弃并告警。
            logger.warning(
                "后台队列不可用，丢弃消息 | msg_id={}",
                str(message_data.get("message_id", ""))[:20],
            )
            inc("sdt_bot_queue_dropped_total", {"reason": "not_ready"})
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
            inc("sdt_bot_queue_dropped_total", {"reason": "full"})
            # 队列满时给用户一条提示，避免「问题发出去却完全没反应」。
            # _enqueue 经 call_soon_threadsafe 在主循环内执行，可安全 create_task；
            # 万一不在循环内（如单测直接调用），跳过提示而不是留下未 await 的协程。
            try:
                self._loop.create_task(self._notify_queue_full(message_data))  # type: ignore[union-attr]
            except (RuntimeError, AttributeError):
                pass

    async def _notify_queue_full(self, message_data: dict[str, Any]) -> None:
        """队列满时回一条忙碌提示（失败静默，不影响主流程）。"""
        from src.bot.sender import DingTalkMessageSender

        webhook = message_data.get("session_webhook", "")
        conv = message_data.get("conversation_id", "")
        text = "当前咨询量较大，你的问题暂未进入处理队列，请稍后再问一次。"
        client = getattr(self.handler, "sender", None)
        if not isinstance(client, DingTalkMessageSender):
            return
        try:
            if webhook:
                await client.reply_markdown_via_webhook(
                    webhook_url=webhook, title="提示", text=text,
                )
            elif conv:
                await client.send_text(conv, text)
        except Exception as e:
            logger.debug("队列满提示发送失败 | error={}", str(e))

    @staticmethod
    def _parse_card_callback(callback: Any) -> dict[str, Any] | None:
        """
        解析卡片按钮回调，提取「反馈类型 + 问答记录 ID」。

        钉钉真实回调结构（2026-12-04 实测）：
            content = {"cardPrivateData": {"actionIds": [...],
                                           "params": {"id": "feedback_resolved:<rec>",
                                                      "text": "✅ 已解决"}}}
        即按钮自定义 id 落在 ``cardPrivateData.params.id``。也兼容早前假定的
        ``params.actionId`` / 扁平 ``actionId``，以及不同 SDK 版本把 content
        直接放 ``value`` 字段的情况。

        Args:
            callback: Stream 的 CallbackMessage

        Returns:
            {"feedback": "resolved"/"useless", "record_id": ..., "user_id": ...}；
            不是反馈按钮时返回 None
        """
        try:
            from dingtalk_stream import CardCallbackMessage

            data = getattr(callback, "data", None)
            if not isinstance(data, dict):
                return None
            msg = CardCallbackMessage.from_dict(data)

            # content 优先；缺失/空时回退 value 里的同结构 JSON。
            content = msg.content if isinstance(msg.content, dict) else None
            if not content:
                content = _load_json_maybe(data.get("value"))
            if not isinstance(content, dict):
                return None

            # 结构化原始回调（便于排查 A2UI 与旧卡片的差异）
            logger.info(
                "卡片回调原始结构 | content={}",
                _json_compact(content)[:600],
            )

            # ── A2UI：a2uiEvent.action.context 里带 kind/record_id ──
            # A2UI 回调的 content 不含 outTrackId（实测），卡片实例 ID 在
            # 外层 data 的 outTrackId，由 CardCallbackMessage 解析到 card_instance_id。
            info = RouterCardPayload.extract_a2ui_action(content)
            if info is not None:
                if not info.get("out_track_id"):
                    info["out_track_id"] = (
                        getattr(msg, "card_instance_id", "")
                        or data.get("outTrackId", "")
                    )
                info["user_id"] = info.get("user_id") or getattr(msg, "user_id", "")
                return info

            # ── 旧普通卡片：cardPrivateData.params.id = kind:record_id ──
            action = RouterCardPayload.extract_button_id(content)
            if not action or ":" not in str(action):
                return None
            kind, record_id = str(action).split(":", 1)
            if kind not in ("feedback_resolved", "feedback_useless"):
                return None
            return {
                "feedback": "resolved" if kind == "feedback_resolved" else "useless",
                "record_id": record_id,
                "user_id": getattr(msg, "user_id", "") or "",
                "out_track_id": getattr(msg, "card_instance_id", "") or content.get("outTrackId", ""),
            }
        except Exception as e:
            logger.warning("解析卡片回调失败 | error={}", str(e))
            return None

    def _submit_card_feedback(self, payload: dict[str, Any]) -> None:
        """把卡片反馈投递到主循环处理（线程安全）。"""
        if self._loop is None:
            logger.warning("主循环不可用，丢弃卡片反馈 | record={}", payload.get("record_id"))
            return
        self._loop.call_soon_threadsafe(
            lambda: asyncio.create_task(self._handle_card_feedback(payload))
        )

    async def _handle_card_feedback(self, payload: dict[str, Any]) -> None:
        """
        处理卡片按钮点击。

        - 点「没解决」且未带原因 → 展开原因选择，不落库；
        - 点原因 / 点「有帮助」 → 落库反馈（含原因）+ 把卡片改成「已提交」态。

        Args:
            payload: {"feedback","record_id","user_id","out_track_id","reason"}
        """
        repo = getattr(self.handler.qa_service, "question_repo", None)
        record_id = payload.get("record_id", "")
        if repo is None or not record_id:
            return
        card_client = getattr(self.handler, "card_client", None)
        track = payload.get("out_track_id", "")
        feedback = payload["feedback"]
        reason = payload.get("reason", "")
        stage = payload.get("stage", "")

        # 点「没解决」且尚未选原因：先展开原因选择
        if feedback == "useless" and not reason and stage != "submit":
            if card_client is not None and track and hasattr(card_client, "show_reasons"):
                try:
                    await card_client.show_reasons(track, "", record_id=record_id)
                    logger.info("已展开没解决原因选择 | record={}", record_id[:8])
                except Exception as e:
                    logger.warning("展开原因选择失败 | error={}", str(e))
            return

        # 选原因阶段（stage=select）：只重绘选中高亮，不提交
        if stage == "select":
            if card_client is not None and track and hasattr(card_client, "show_reasons"):
                try:
                    await card_client.show_reasons(
                        track, "", record_id=record_id, selected=reason,
                    )
                    logger.info("原因已选中 | record={} | reason={}", record_id[:8], reason)
                except Exception as e:
                    logger.warning("原因选中重绘失败 | error={}", str(e))
            return

        try:
            ok = repo.set_feedback(record_id, feedback, reason)
            logger.info(
                "卡片反馈已记录 | record={} | feedback={} | reason={} | ok={}",
                record_id[:8], feedback, reason or "-", ok,
            )
        except Exception as e:
            logger.error("卡片反馈落库失败 | record={} | error={}", record_id[:8], str(e))

        # 评测样本回流（#27）：正样本直接取 trace 首卡作 gold，负样本进待补 gold。
        self.handler.capture_feedback_case(record_id, feedback, reason)

        # 负面反馈（点「没解决」并选了原因）→ 自动进补卡审核队列。
        # 这是「答了但答得不好」最主要的发现渠道，必须回流到审核。
        if feedback == "useless":
            try:
                self.handler.enqueue_review_draft(record_id, reason=reason)
            except Exception as e:
                logger.warning("反馈入审核队列失败（不影响反馈记录） | error={}", str(e))

        # 审核库（MySQL）：按 record_id upsert 反馈字段（问答行已在落库时写过）
        try:
            from datetime import datetime

            from src.infrastructure.qa_audit_store import get_record_store

            store = get_record_store()
            if store.enabled:
                store.save_feedback(
                    record_id, feedback, reason or "",
                    feedback_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                )
        except Exception as e:
            logger.warning("审核库反馈写入异常（不影响问答） | error={}", str(e))

        # 把卡片改成「已提交」态：正文追加确认行，不再显示按钮。
        # 回调 payload 不含正文（按钮 context 只带 record_id），跨副本/重启后
        # 进程内缓存为空，故把 record_id 一并传下去，由 CardClient 回库重建。
        if card_client is not None and track and hasattr(card_client, "mark_submitted"):
            try:
                await card_client.mark_submitted(
                    track, "", feedback, reason, record_id=record_id,
                )
            except Exception as e:
                logger.warning("卡片已提交态更新失败 | error={}", str(e))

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
        启动 Stream 连接。

        **传输层放在守护线程里跑 SDK 的阻塞循环**，业务回调经
        ``call_soon_threadsafe`` 回到主事件循环的队列——这样：
        - SDK 的 ``open_connection()`` 用的是无超时的阻塞 ``requests.post``，
          放主循环会卡死 FastAPI 与后台 worker，必须在独立线程；
        - 业务处理（RAG/LLM/Redis）仍在主循环，不会跨 loop 使用单例；
        - 守护线程不阻塞进程退出。

        SDK 的 ``start_forever`` 自带无限重连 + 3s 退避，内部 ``asyncio.run``
        的事件循环只承载 WebSocket 收发与我们的入队回调，安全。

        注意: SDK 会读取 HTTP(S)_PROXY，桌面端注入的代理端口重启后会失联。
        这里在连接线程运行期间清除代理变量，强制直连钉钉（国内服务）。
        """
        proxy_vars = (
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
            "http_proxy", "https_proxy", "all_proxy",
        )
        saved_proxies = {k: os.environ.pop(k, None) for k in proxy_vars}
        removed = [k for k, v in saved_proxies.items() if v]
        if removed:
            logger.info("Stream 连接期间禁用代理 | vars={}", removed)

        def _run() -> None:
            try:
                # 阻塞调用：SDK 内部 while True 自动重连
                self._stream_client.start_forever()
            except Exception as e:
                logger.error("Stream 连接线程异常退出 | error={}", str(e))
            finally:
                # 线程内恢复代理变量
                for k, v in saved_proxies.items():
                    if v is not None:
                        os.environ[k] = v

        logger.info("🚀 启动钉钉 Stream 连接线程（守护线程）...")
        self._conn_thread = threading.Thread(
            target=_run, name="dingtalk-stream", daemon=True
        )
        self._conn_thread.start()

    async def stop(self) -> None:
        """
        优雅关闭 Stream 连接与后台 worker。
        """
        logger.info("正在关闭 Stream 连接...")
        self._running = False

        # 停止后台 worker
        await self._stop_workers()

        # 尝试关闭 stream client（守护线程会在 websocket 关闭/连接失败后自行结束）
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
        if self._conn_thread is not None:
            # 守护线程不阻塞进程退出；这里只等一个短窗口让其自然收尾
            self._conn_thread.join(timeout=3.0)
            self._conn_thread = None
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

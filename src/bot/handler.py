"""消息处理模块。

本模块实现了钉钉消息的处理逻辑，负责接收群内 @机器人 的消息，
提取问题文本，异步调用 QAService 生成回答，并通过消息发送器回复结果。

主要类:
- BotHandler: 消息处理器，编排消息接收→处理→回复的完整流程

典型用法:
    >>> from src.bot.handler import BotHandler
    >>> handler = BotHandler(
    ...     qa_service=qa_service,
    ...     sender=sender,
    ...     session_manager=session_manager,
    ... )
    >>> await handler.on_message(message_data)
"""

import asyncio
import re
import time
from typing import TYPE_CHECKING, Any

from loguru import logger

from src.bot.sender import DingTalkMessageSender
from src.bot.session import SessionManager
from src.config import settings
from src.domain.enums import AnswerStatus
from src.domain.exceptions import LLMServiceError, QuestionProcessingError
from src.domain.models import Answer, Message
from src.services.qa_service import QAService
from src.shared.constants import DISCLAIMER_MESSAGE

if TYPE_CHECKING:
    from src.services.duty_service import DutyService
    from src.services.vision_service import VisionService


class BotHandler:
    """
    钉钉消息处理器。

    负责处理群内 @机器人 的消息，编排完整的消息处理流程:
    1. 检测是否为 @机器人 的消息
    2. 去重检查（消息 ID）
    3. 限流检查（同一用户 60 秒内不重复处理）
    4. 即时回复 "正在思考..."
    5. 提取问题文本（去除 @部分）
    6. 异步调用 QAService 生成回答
    7. 发送回答或兜底错误消息
    8. 更新会话历史

    Attributes:
        qa_service: 问答服务实例
        sender: 消息发送器
        session_manager: 会话管理器
        rate_limit_seconds: 同一用户限流间隔（秒）
        max_question_length: 最大问题长度

    Example:
        >>> handler = BotHandler(qa_service=qa, sender=sender, session_manager=sm)
        >>> await handler.on_message({
        ...     "conversation_id": "conv_123",
        ...     "sender_id": "user_456",
        ...     "text": "@机器人 如何创建订单?",
        ...     "message_id": "msg_789",
        ... })
    """

    def __init__(
        self,
        qa_service: QAService,
        sender: DingTalkMessageSender,
        session_manager: SessionManager,
        rate_limit_seconds: int | None = None,
        max_question_length: int = 2000,
        duty_service: "DutyService | None" = None,
        duty_admin_ids: list[str] | None = None,
        vision_service: "VisionService | None" = None,
    ):
        """
        初始化消息处理器。

        Args:
            qa_service: QAService 实例
            sender: DingTalkMessageSender 实例
            session_manager: SessionManager 实例
            rate_limit_seconds: 同一用户限流间隔（秒），默认从配置读取
            max_question_length: 最大问题长度
            duty_service: 值班排班服务（可选，缺失则关闭值班相关功能）
            duty_admin_ids: 允许登记值班的 staffId 列表；为空表示不限制
            vision_service: 截图识别服务（可选，缺失则不处理图片消息）
        """
        self.qa_service = qa_service
        self.sender = sender
        self.session_manager = session_manager
        self.rate_limit_seconds: int = (
            rate_limit_seconds if rate_limit_seconds is not None
            else settings.RATE_LIMIT_PER_USER
        )
        self.max_question_length = max_question_length
        self.duty_service = duty_service
        self.duty_admin_ids: set[str] = set(duty_admin_ids or [])
        self.vision_service = vision_service

        # 去重: 记录已处理的消息 ID（防止重复处理）
        self._processed_message_ids: set[str] = set()
        self._processed_ids_lock = asyncio.Lock()

        # 限流: 记录每个用户最后一次提问的时间
        self._user_last_ask_time: dict[str, float] = {}
        self._rate_limit_lock = asyncio.Lock()

        # 每个会话最近一次的截图识别内容，支持「先发图、再追问图里写了什么」
        self._recent_image: dict[str, tuple[str, float]] = {}

        logger.info(
            "BotHandler 初始化 | rate_limit={}s | max_length={}",
            self.rate_limit_seconds,
            self.max_question_length,
        )

    async def on_message(self, message_data: dict[str, Any]) -> None:
        """
        处理收到的钉钉消息（Stream 回调入口）。

        完整的处理流程:
        1. 检测 @提及
        2. 去重检查
        3. 限流检查
        4. 提取问题文本
        5. 发送即时反馈
        6. 异步调用 QAService
        7. 发送回答
        8. 更新会话历史

        Args:
            message_data: 消息数据字典，包含以下字段:
                - conversation_id: 会话 ID
                - sender_id: 发送人 ID
                - sender_nick: 发送人昵称
                - text: 消息文本
                - message_id: 消息 ID
                - conversation_type: 会话类型（"1" 单聊, "2" 群聊）
        """
        start_time = time.time()

        # 提取消息字段
        conversation_id = message_data.get("conversation_id", "")
        sender_id = message_data.get("sender_id", "")
        # 用于 @ 的真实 userId（staffId）；sender_id 是加密 openId，不能用于 @
        sender_staff_id = message_data.get("sender_staff_id", "")
        sender_nick = message_data.get("sender_nick", "")
        raw_text = message_data.get("text", "")
        message_id = message_data.get("message_id", "")
        session_webhook = message_data.get("session_webhook", "")
        is_in_at_list = message_data.get("is_in_at_list")

        logger.info(
            "收到消息 | sender={}({}) | text={} | msg_id={}",
            sender_nick,
            sender_id[:10] if sender_id else "N/A",
            raw_text[:50] if raw_text else "",
            message_id[:20] if message_id else "N/A",
        )

        # ── 0. @ 机器人校验 ──
        # is_in_at_list 只有在明确为 False 时不处理；None/缺失时不做拦截，
        # 避免不同钉钉版本字段缺失导致机器人彻底不响应。
        if is_in_at_list is False:
            logger.debug("消息未 @ 机器人，跳过 | msg_id={}", message_id[:20])
            return

        # ── 1. 去重检查 ──
        if message_id and await self._is_duplicate(message_id):
            logger.debug("重复消息，跳过 | message_id={}", message_id[:20])
            return

        # ── 2. 限流检查 ──
        if sender_id and await self._is_rate_limited(sender_id):
            logger.info(
                "用户被限流 | sender={} | interval={}s",
                sender_id[:10],
                self.rate_limit_seconds,
            )
            try:
                await self.sender.send_text(
                    conversation_id,
                    "⏱️ 提问太快啦，请稍等几秒再问。",
                )
            except Exception as e:
                logger.error("发送限流提示失败 | error={}", str(e))
            return

        # ── 3. 提取问题文本 ──
        question_text = self._extract_question(raw_text)
        image_codes = message_data.get("image_codes") or []
        # 纯文本无图 → 跳过；纯图或图文混合 → 继续走截图识别
        if not question_text and not image_codes:
            logger.debug("问题文本为空且无图片，跳过 | raw_text={}", raw_text[:50])
            return

        # ── 3.4 反馈拦截 ──
        # 用户 @机器人 回复「已解决 / 没用」，用于标注上一轮问答的效果。
        if self._looks_like_feedback(question_text):
            await self._handle_feedback(
                conversation_id, session_webhook, sender_id, question_text
            )
            return

        # ── 3.5 值班登记拦截 ──
        # 登记消息不能进 RAG / 会话，必须在问题处理之前分流。
        if self.duty_service and self._looks_like_registration(
            question_text, message_data.get("at_users") or []
        ):
            await self._handle_duty_registration(
                conversation_id=conversation_id,
                session_webhook=session_webhook,
                sender_nick=sender_nick,
                sender_staff_id=sender_staff_id,
                question_text=question_text,
                message_data=message_data,
            )
            return

        # ── 3.6 截图识别 ──
        # 视觉模型只把图转成文字，真正作答仍走同一 RAG 链路。
        image_context = ""
        if image_codes:
            vision = await self._recognize_images(
                image_codes, question_text, conversation_id, session_webhook
            )
            if vision is None:
                return  # 已向用户提示失败
            image_context = vision
            # 记住本轮截图内容：用户常常先发图、再单独发一句「图片里报的什么问题」
            session_key = self._session_key(conversation_id, sender_id)
            self._remember_image(session_key, vision)
            # 纯图消息没有文字，补一个占位问题（Question.text 要求非空）
            if not question_text:
                question_text = "请根据我发送的截图，告诉我这是什么情况、该怎么处理。"
        elif self._refers_to_image(question_text):
            # 本条只发了文字但提到「图片/截图」：复用该会话最近一次截图内容
            session_key = self._session_key(conversation_id, sender_id)
            cached = self._recall_image(session_key)
            if cached:
                image_context = cached
                logger.info("复用最近截图上下文 | text={}", question_text[:50])

        # 长度校验
        if len(question_text) > self.max_question_length:
            logger.info("问题过长，截断 | original_len={}", len(question_text))
            question_text = question_text[:self.max_question_length]

        # ── 4. 发送即时反馈 ──
        hint_message_id = ""
        try:
            if session_webhook:
                hint_message_id = await self.sender.send_thinking_hint_via_webhook(session_webhook)
            else:
                hint_message_id = await self.sender.send_thinking_hint(conversation_id)
        except Exception as e:
            logger.warning("发送即时反馈失败 | error={}", str(e))

        # ── 5. 限流时间更新（会话写入推迟到回答完成后，
        #        否则当前问题会既进历史又当当前问题，Prompt 里出现两次）──
        if sender_id:
            await self._update_rate_limit(sender_id)

        # 会话键带发送人：群聊里多人共用一个 conversation_id，
        # 只用群 ID 会让 A 的提问污染 B 的上下文。
        session_key = self._session_key(conversation_id, sender_id)

        # ── 6. 调用 QAService 生成回答 ──
        try:
            answer = await self.qa_service.ask(
                question_text=question_text,
                conversation_id=conversation_id,
                sender_id=sender_id,
                session_key=session_key,
                image_context=image_context,
            )
            if image_context:
                logger.info(
                    "已带截图内容进入问答 | image_ctx_len={} | text={}",
                    len(image_context), question_text[:50],
                )

            # ── 7. 发送回答（@提问人，未命中时追加 @ 今日值班人）──
            # 仅当拿到真实 userId(staffId) 时才 @；正文展示昵称，atUserIds 用工号触发提醒
            at_ids = [sender_staff_id] if sender_staff_id else []
            at_names = [sender_nick] if (sender_staff_id and sender_nick) else []
            answer = self._attach_duty_on_no_match(answer, at_ids, at_names)
            await self._send_answer(
                conversation_id=conversation_id,
                session_webhook=session_webhook,
                at_user_ids=at_ids or None,
                at_names=at_names or None,
                answer=answer,
            )

            # ── 8. 记录本轮问答到会话 ──
            # 放在回答之后写入：改写器读历史时不包含当前问题，
            # Prompt 里也就不会出现「历史末条 = 当前问题」的重复。
            self.session_manager.add_message(
                session_key, Message(role="user", content=question_text)
            )
            self.session_manager.add_message(
                session_key, Message(role="assistant", content=answer.text)
            )

            latency = time.time() - start_time
            logger.info(
                "消息处理完成 | sender={} | status={} | confidence={:.2f} | latency={:.1f}s",
                sender_nick,
                answer.status.value,
                answer.confidence,
                latency,
            )

        except QuestionProcessingError as e:
            logger.error("问题处理失败 | error={}", str(e))
            await self._handle_error(conversation_id, session_webhook, hint_message_id, str(e))

        except LLMServiceError as e:
            logger.error("LLM 服务异常 | error={}", str(e))
            await self._handle_error(
                conversation_id,
                session_webhook,
                hint_message_id,
                "⚠️ 服务繁忙，请稍后再试。",
            )

        except Exception as e:
            logger.exception("消息处理未知异常 | error={}", str(e))
            await self._handle_error(
                conversation_id,
                session_webhook,
                hint_message_id,
                "⚠️ 暂时无法回答您的问题，请联系管理员。",
            )

    async def _is_duplicate(self, message_id: str) -> bool:
        """
        检查消息是否重复。

        Args:
            message_id: 消息 ID

        Returns:
            True 表示重复，False 表示新消息
        """
        async with self._processed_ids_lock:
            if message_id in self._processed_message_ids:
                return True
            self._processed_message_ids.add(message_id)

            # 防止集合无限增长，保留最近 1000 条
            if len(self._processed_message_ids) > 1000:
                # 清除一半（简单策略）
                to_remove = list(self._processed_message_ids)[:500]
                for mid in to_remove:
                    self._processed_message_ids.discard(mid)

            return False

    async def _is_rate_limited(self, sender_id: str) -> bool:
        """
        检查用户是否被限流。

        Args:
            sender_id: 用户 ID

        Returns:
            True 表示被限流，False 表示可以处理
        """
        async with self._rate_limit_lock:
            last_time = self._user_last_ask_time.get(sender_id, 0)
            elapsed = time.time() - last_time
            return elapsed < self.rate_limit_seconds

    async def _update_rate_limit(self, sender_id: str) -> None:
        """
        更新用户的限流时间戳。

        Args:
            sender_id: 用户 ID
        """
        async with self._rate_limit_lock:
            self._user_last_ask_time[sender_id] = time.time()

            # 防止字典无限增长，清理超过 10 分钟的记录
            now = time.time()
            expired = [
                uid for uid, ts in self._user_last_ask_time.items()
                if now - ts > 600
            ]
            for uid in expired:
                del self._user_last_ask_time[uid]

    @staticmethod
    def _session_key(conversation_id: str, sender_id: str) -> str:
        """
        构造会话键。

        群聊里同一个 conversation_id 有多人提问，会话必须按人隔离，
        否则 A 的提问会进 B 的上下文。单聊时 sender_id 唯一，等价于群 ID。

        Args:
            conversation_id: 会话 ID（群或单聊）
            sender_id: 发送人 ID

        Returns:
            会话键；缺少发送人时退回群 ID
        """
        return f"{conversation_id}:{sender_id}" if sender_id else conversation_id

    def _extract_question(self, raw_text: str) -> str:
        """
        从原始消息文本中提取问题内容。

        去除 @机器人 的部分、多余空白字符。

        注意: 钉钉的 @ 后面可能紧跟正文（无空格），如 "@机器人怎么下单"。
        因此不能简单地用 `@\\S+` 匹配——那样会把正文一并吃掉。
        这里改为移除开头的 @提及（@ 后到第一个空白为止，或整段），
        并额外处理 @ 与正文之间无空格的情况。

        Args:
            raw_text: 原始消息文本

        Returns:
            提取后的问题文本，为空时返回空字符串
        """
        if not raw_text:
            return ""

        text = raw_text.strip()

        # 1. 移除开头的 @提及（@ 后无空白的连续字符，通常是机器人名）
        #    仅在开头处理，避免误删正文中提到的 @某人
        text = re.sub(r"^@\S+\s*", "", text)

        # 2. 移除形如 "@机器人名 正文" 中的 @部分（存在于开头位置）
        #    如果上一步后仍有 @ 开头（例如多个 @），继续剥离
        text = re.sub(r"^(?:@\S+\s*)+", "", text)

        # 3. 去除零宽字符和多余空白
        text = re.sub(r"^[\s\u200b\u200c\u200d\ufeff]+", "", text)
        text = re.sub(r"\s+", " ", text).strip()

        return text

    async def _recognize_images(
        self,
        image_codes: list[str],
        question_text: str,
        conversation_id: str,
        session_webhook: str,
    ) -> str | None:
        """
        识别截图并返回文字描述；失败时向用户提示并返回 None。

        Args:
            image_codes: 图片 downloadCode 列表
            question_text: 用户随图发送的文字（可为空）
            conversation_id: 会话 ID
            session_webhook: 回调 webhook（可为空）

        Returns:
            识别出的文字描述；不可用或失败时返回 None（调用方应中止处理）
        """
        if self.vision_service is None or not self.vision_service.enabled:
            await self._reply_plain(
                conversation_id, session_webhook,
                "暂时无法识别图片，请用文字描述一下您的问题。",
            )
            return None

        try:
            result = await self.vision_service.describe_images(
                image_codes, question_text
            )
        except Exception as e:
            logger.error("截图识别异常 | error={}", str(e))
            await self._reply_plain(
                conversation_id, session_webhook,
                "图片识别失败，请稍后再试或用文字描述问题。",
            )
            return None

        if not result.ok:
            logger.warning("截图识别未成功 | reason={}", result.error)
            await self._reply_plain(
                conversation_id, session_webhook,
                "没能看清这张图，请用文字描述一下问题，或发张更清晰的截图。",
            )
            return None

        logger.info("截图识别内容 | text={}", result.text[:200])
        return result.text

    async def _reply_plain(
        self,
        conversation_id: str,
        session_webhook: str,
        text: str,
    ) -> None:
        """
        发送一条简短提示（优先 webhook 回原群）。

        Args:
            conversation_id: 会话 ID
            session_webhook: 回调 webhook（可为空）
            text: 提示文本
        """
        if session_webhook:
            try:
                await self.sender.reply_markdown_via_webhook(
                    webhook_url=session_webhook, title="提示", text=text,
                )
                return
            except Exception as e:
                logger.warning("提示 webhook 发送失败，回退群发 | error={}", str(e))
        try:
            await self.sender.send_markdown(
                conversation_id=conversation_id, title="提示", text=text,
            )
        except Exception as e:
            logger.error("发送提示失败 | error={}", str(e))

    def _refers_to_image(self, text: str) -> bool:
        """
        判断一句文字提问是否在指代「刚才那张图」。

        Args:
            text: 用户文本

        Returns:
            True 表示文本提到图片/截图相关内容
        """
        if not text:
            return False
        markers = ("图片", "截图", "图里", "图中", "看图", "这张图", "上面那张")
        return any(m in text for m in markers)

    def _remember_image(self, session_key: str, context: str) -> None:
        """缓存会话最近一次的截图识别内容（10 分钟有效）。"""
        self._recent_image[session_key] = (context, time.time())
        # 防止无限增长
        if len(self._recent_image) > 500:
            now = time.time()
            for k in [k for k, (_, ts) in self._recent_image.items() if now - ts > 600]:
                self._recent_image.pop(k, None)

    def _recall_image(self, session_key: str) -> str:
        """取会话最近一次截图内容；超过 10 分钟视为过期返回空串。"""
        item = self._recent_image.get(session_key)
        if not item:
            return ""
        context, ts = item
        if time.time() - ts > 600:
            self._recent_image.pop(session_key, None)
            return ""
        return context

    def _looks_like_feedback(self, text: str) -> bool:
        """
        判断一条消息是否为反馈指令（很短且含明确反馈词）。

        只认短句，避免把「这个问题已解决了吗」之类的正常提问误当反馈。

        Args:
            text: 已剥离 @ 的文本

        Returns:
            True 表示应按反馈处理
        """
        compact = (text or "").strip()
        return compact in {
            "已解决", "解决了", "问题已解决", "有用", "答案有用",
            "没用", "未解决", "没解决", "还是不行", "答非所问",
        }

    async def _handle_feedback(
        self,
        conversation_id: str,
        session_webhook: str,
        sender_id: str,
        text: str,
    ) -> None:
        """
        记录用户对上一轮未命中问答的反馈。

        Args:
            conversation_id: 会话 ID
            session_webhook: 回调 webhook（可为空）
            sender_id: 反馈人 ID（用于定位其最近未命中记录）
            text: 反馈文本
        """
        repo = getattr(self.qa_service, "question_repo", None)
        if repo is None or not hasattr(repo, "find_latest_unresolved"):
            await self._reply_plain(conversation_id, session_webhook, "收到你的反馈，谢谢。")
            return

        negative = text in {"没用", "未解决", "没解决", "还是不行", "答非所问"}
        feedback = "useless" if negative else "resolved"

        record_id = repo.find_latest_unresolved(sender_id)
        if not record_id:
            await self._reply_plain(
                conversation_id, session_webhook,
                "没有找到可标记的最近提问，不过你的反馈已记录，谢谢。",
            )
            return

        repo.set_feedback(record_id, feedback)
        logger.info(
            "收到问答反馈 | sender={} | feedback={} | record={}",
            sender_id[:10], feedback, record_id,
        )
        reply = (
            "已标记为「未解决」，我们会持续跟进。" if negative
            else "已标记为「已解决」，谢谢反馈！"
        )
        await self._reply_plain(conversation_id, session_webhook, reply)

    def _looks_like_registration(self, text: str, at_users: list[dict]) -> bool:
        """
        判断一条消息是否为值班登记指令。

        条件：文本含「值班/排班」关键词，且至少 @ 了一个带 staffId 的人。
        这样普通提问里出现「值班」二字不会误触发。

        Args:
            text: 已剥离 @ 的消息文本
            at_users: 消息中 @ 的用户列表

        Returns:
            True 表示应按登记处理
        """
        if not any(kw in text for kw in ("值班", "排班")):
            return False
        return any((u.get("staff_id") or "").strip() for u in at_users or [])

    async def _handle_duty_registration(
        self,
        conversation_id: str,
        session_webhook: str,
        sender_nick: str,
        sender_staff_id: str,
        question_text: str,
        message_data: dict[str, Any],
    ) -> None:
        """
        处理值班登记指令，写入名单并回读确认。

        Args:
            conversation_id: 会话 ID
            session_webhook: 回调 webhook（可为空）
            sender_nick: 登记人昵称
            sender_staff_id: 登记人 staffId
            question_text: 已剥离 @ 的消息文本
            message_data: 原始消息数据（含 at_users / chatbot_user_id）
        """
        if self.duty_admin_ids and sender_staff_id not in self.duty_admin_ids:
            text = "抱歉，仅管理员可以登记值班名单。"
        else:
            from src.services.duty_service import build_registration_reply

            result = self.duty_service.register_from_message(
                text=question_text,
                at_users=message_data.get("at_users") or [],
                updated_by=sender_staff_id or sender_nick,
                chatbot_user_id=message_data.get("chatbot_user_id") or "",
            )
            if result.ok:
                text = build_registration_reply(result, self.duty_service.describe_rotation())
                logger.info(
                    "值班名单登记完成 | count={} | by={}",
                    len(result.members),
                    sender_nick,
                )
            else:
                text = (
                    "没有识别到可登记的值班人。请 @机器人，再分别 @ 每位值班人，"
                    "并在各自 @ 后写上名字，例如：值班 @张三 张三 @李四 李四"
                )
                logger.info("值班登记未生效 | reason={} | by={}", result.reason, sender_nick)

        # 发送确认（优先 webhook 回原群）
        if session_webhook:
            try:
                await self.sender.reply_markdown_via_webhook(
                    webhook_url=session_webhook,
                    title="值班登记",
                    text=text,
                )
                return
            except Exception as e:
                logger.warning("登记确认 webhook 发送失败，回退群发 | error={}", str(e))

        await self.sender.send_markdown(
            conversation_id=conversation_id,
            title="值班登记",
            text=text,
        )

    def _attach_duty_on_no_match(
        self,
        answer: Answer,
        at_ids: list[str],
        at_names: list[str],
    ) -> Answer:
        """
        未命中时 @ 今日值班人；所有回答统一追加反馈提示。

        反馈提示必须覆盖全部回复：success 也可能「答非所问 / 太简陋」，
        这类问题只有靠用户标「没用」才能被发现（见 evolution_service）。

        Args:
            answer: 原始回答
            at_ids: 待 @ 的用户 ID 列表（原地追加）
            at_names: 待 @ 的姓名列表（原地追加）

        Returns:
            追加了值班提示 / 反馈提示的 Answer
        """
        extra = ""

        if answer.status == AnswerStatus.NO_MATCH:
            # 值班人 @（服务缺失时跳过，但仍追加反馈提示）
            if self.duty_service:
                from src.services.duty_service import today_in_tz

                duty = self.duty_service.get_duty_for(today_in_tz())
                if duty and duty.get("staff_id"):
                    if duty["staff_id"] not in at_ids:
                        at_ids.append(duty["staff_id"])
                        at_names.append(duty.get("nick") or duty["staff_id"])
                    nick = duty.get("nick") or "值班人"
                    date_str = today_in_tz().strftime("%m-%d")
                    extra += f"\n\n已 @ {nick}（{date_str} 今日值班）协助处理。"

            extra += (
                "\n\n如果这个回答解决了你的问题，请 @我 回复「已解决」；"
                "没解决可以回复「没用」。"
            )
        elif answer.status == AnswerStatus.SUCCESS:
            # 成功回答只加一行轻量提示，不打扰阅读
            extra += "\n\n如果没解决问题，可以 @我 回复「没用」。"

        if not extra:
            return answer
        return answer.model_copy(update={"text": answer.text + extra})

    async def _send_answer(
        self,
        conversation_id: str,
        session_webhook: str,
        at_user_ids: list[str] | None,
        at_names: list[str] | None,
        answer: Answer,
    ) -> None:
        """
        发送回答消息，并 @ 提问人。

        发送策略（按优先级）:
        1. 有 session_webhook → 通过 webhook 回复到原群（推荐，支持 @）
        2. 否则 → 通过 robotCode 群发接口发送（支持 @）

        注意: 不再走 "更新思考中消息" 的路径，因为钉钉机器人消息更新接口
        默认不可用，会导致回答静默丢失。

        Args:
            conversation_id: 会话 ID
            session_webhook: Stream 回调中的 session_webhook（可为空）
            at_user_ids: 需要 @ 的用户 ID 列表（工号，用于触发提醒）
            at_names: 与 ID 对应的显示姓名（正文展示用）
            answer: 回答对象
        """
        formatted_text = self._format_answer(answer)

        # ── 首选: session_webhook 回复 ──
        if session_webhook:
            try:
                await self.sender.reply_markdown_via_webhook(
                    webhook_url=session_webhook,
                    title="回答",
                    text=formatted_text,
                    at_user_ids=at_user_ids,
                    at_names=at_names,
                )
                logger.debug("已通过 webhook 回复回答 | at_count={}", len(at_user_ids or []))
                return
            except Exception as e:
                logger.warning(
                    "webhook 回复失败，回退到群发接口 | error={}", str(e)
                )

        # ── 回退: robotCode 群发接口 ──
        await self.sender.send_markdown(
            conversation_id=conversation_id,
            title="回答",
            text=formatted_text,
            at_user_ids=at_user_ids,
            at_names=at_names,
        )

    def _format_answer(self, answer: Answer) -> str:
        """
        格式化回答内容。

        群里的用户只关心答案本身，不展示命中了哪些知识卡，
        只在末尾附一句免责声明。若 LLM 已自行输出来源/免责声明，
        先清理再统一追加。

        Args:
            answer: 回答对象

        Returns:
            格式化后的 Markdown 文本
        """
        text = answer.text.rstrip()

        # 清理 LLM 可能自行输出的套话（来源、免责声明），统一由系统追加
        text = re.sub(
            r"\n*-{3,}\s*\n*\**参考来源\**[:：].*$",
            "",
            text,
            flags=re.DOTALL | re.MULTILINE,
        )
        text = re.sub(r"\n*参考来源[:：].*$", "", text, flags=re.DOTALL | re.MULTILINE)
        text = re.sub(
            r"\n*>\s*[💡\s]*如有疑问请以实际系统(操作)?为准。?\s*$",
            "",
            text,
        )
        text = text.rstrip()

        return f"{text}{DISCLAIMER_MESSAGE}"

    async def _handle_error(
        self,
        conversation_id: str,
        session_webhook: str,
        hint_message_id: str,
        error_text: str,
    ) -> None:
        """
        处理错误情况，向用户发送错误提示。

        同样优先使用 session_webhook 回复，失败再回退到群发接口。

        Args:
            conversation_id: 会话 ID
            session_webhook: Stream 回调中的 session_webhook（可为空）
            hint_message_id: "思考中..." 消息的 ID（保留参数以兼容调用方）
            error_text: 错误提示文本
        """
        if session_webhook:
            try:
                await self.sender.reply_markdown_via_webhook(
                    webhook_url=session_webhook,
                    title="提示",
                    text=error_text,
                )
                return
            except Exception as e:
                logger.warning("webhook 发送错误提示失败，回退群发 | error={}", str(e))

        try:
            await self.sender.send_error_message(conversation_id, error_text)
        except Exception as e:
            logger.error("发送错误消息也失败 | error={}", str(e))

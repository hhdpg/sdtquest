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

from src.bot.runtime_state import ImageContextCache, MessageDeduper, RateLimiter
from src.bot.sender import DingTalkMessageSender
from src.bot.session import SessionManager
from src.config import settings
from src.domain.enums import AnswerStatus
from src.domain.exceptions import LLMServiceError, QuestionProcessingError
from src.domain.models import Answer, Message
from src.services.qa_service import QAService
from src.shared.commands import (
    is_negative_feedback,
    match_command,
    refers_to_image,
)
from src.services.source_links import format_reference_markdown

if TYPE_CHECKING:
    from src.services.duty_service import DutyService
    from src.services.vision_service import VisionService


# 统一追加在 Markdown 回复末尾的免责声明。原放在 shared/constants.py，
# 该模块因与 config 存在数值冲突已删除，文案就近定义在使用处。
DISCLAIMER_MESSAGE = "\n\n> 💡 如有疑问请以实际系统操作为准。"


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
        deduper: "MessageDeduper | None" = None,
        rate_limiter: "RateLimiter | None" = None,
        image_cache: "ImageContextCache | None" = None,
        card_client: "Any | None" = None,
        draft_service: "Any | None" = None,
    ):
        """
        初始化消息处理器。

        Args:
            qa_service: QAService 实例
            sender: DingTalkMessageSender 实例
            session_manager: SessionManager 实例 (async)
            rate_limit_seconds: 同一用户限流间隔（秒），默认从配置读取
            max_question_length: 最大问题长度
            duty_service: 值班排班服务（可选，缺失则关闭值班相关功能）
            duty_admin_ids: 允许登记值班的 staffId 列表；为空表示不限制
            vision_service: 截图识别服务（可选，缺失则不处理图片消息）
            deduper: 消息去重器（可选，缺省用内存）
            rate_limiter: 限流器（可选，缺省用内存）
            image_cache: 截图缓存（可选，缺省用内存）
            card_client: 互动卡片客户端（可选）。传入且启用时，回答以
                流式卡片下发并挂 👍/👎 按钮；否则走整段 markdown 回复。
            draft_service: 补卡草稿服务（可选）。传入后，用户对回答点
                「没解决」时会把该问题自动送进审核队列，供人工补/改卡。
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
        self.card_client = card_client
        self.draft_service = draft_service

        # 运行时状态：去重 / 限流 / 截图缓存（Redis 优先，内存回退）
        self.deduper = deduper or MessageDeduper()
        self.rate_limiter = rate_limiter or RateLimiter(interval_seconds=self.rate_limit_seconds)
        self.image_cache = image_cache or ImageContextCache()

        logger.info(
            "BotHandler 初始化 | rate_limit={}s | max_length={} | state_backend={}",
            self.rate_limit_seconds,
            self.max_question_length,
            "redis" if getattr(deduper, "_redis", None) is not None
            or getattr(session_manager, "_redis", None) is not None else "memory",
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
            await self._remember_image(session_key, vision)
            # 纯图消息没有文字，补一个占位问题（Question.text 要求非空）
            if not question_text:
                question_text = "请根据我发送的截图，告诉我这是什么情况、该怎么处理。"
        elif self._refers_to_image(question_text):
            # 本条只发了文字但提到「图片/截图」：复用该会话最近一次截图内容
            session_key = self._session_key(conversation_id, sender_id)
            cached = await self._recall_image(session_key)
            if cached:
                image_context = cached
                logger.info("复用最近截图上下文 | text={}", question_text[:50])

        # 长度校验
        if len(question_text) > self.max_question_length:
            logger.info("问题过长，截断 | original_len={}", len(question_text))
            question_text = question_text[:self.max_question_length]

        # ── 4. 发送即时反馈 ──
        # 走互动卡片时，卡片首帧本身就是「正在查找」的即时反馈，不再另发一条
        # 文本提示（否则会出现「找到答案」前先弹两条：文本提示 + 卡片）。
        use_card = self._should_use_card(conversation_id, sender_staff_id)
        hint_message_id = ""
        if not use_card:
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
            card_track = ""
            on_chunk = None
            if use_card:
                card_track = await self._open_card(
                    conversation_id=conversation_id,
                    conversation_type=message_data.get("conversation_type", "2") or "2",
                    sender_staff_id=sender_staff_id,
                    question_text=question_text,
                    sender_nick=sender_nick,
                )
                if card_track:
                    on_chunk = self._make_card_streamer(card_track)

            answer = await self.qa_service.ask(
                question_text=question_text,
                conversation_id=conversation_id,
                sender_id=sender_id,
                session_key=session_key,
                image_context=image_context,
                on_chunk=on_chunk,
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
            answer = self._attach_duty_on_no_match(
                answer, at_ids, at_names, with_card=bool(card_track)
            )

            sent = False
            if card_track:
                sent = await self._finish_card(
                    card_track, answer,
                    question_text=question_text, sender_nick=sender_nick,
                    sender_staff_id=sender_staff_id,
                )
                # 卡片无法 @ 值班人，未命中且追加了值班人时补一条简短提醒
                if sent and answer.status == AnswerStatus.NO_MATCH:
                    extra_ids = [i for i in at_ids if i != (sender_staff_id or "")]
                    if extra_ids:
                        names = [n for n in at_names if n not in (sender_nick or "",)]
                        await self._send_duty_reminder(
                            conversation_id, session_webhook, extra_ids, names
                        )
            if not sent:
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
            await self.session_manager.add_message(
                session_key, Message(role="user", content=question_text)
            )
            await self.session_manager.add_message(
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
        检查消息是否重复（去重器，Redis/内存自动选择）。

        Args:
            message_id: 消息 ID

        Returns:
            True 表示重复，False 表示新消息
        """
        return await self.deduper.is_duplicate(message_id)

    async def _is_rate_limited(self, sender_id: str) -> bool:
        """
        检查用户是否被限流。

        Args:
            sender_id: 用户 ID

        Returns:
            True 表示被限流，False 表示可以处理
        """
        return await self.rate_limiter.is_limited(sender_id)

    async def _update_rate_limit(self, sender_id: str) -> None:
        """
        更新用户的限流时间戳。

        Args:
            sender_id: 用户 ID
        """
        await self.rate_limiter.touch(sender_id)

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
        判断一句文字提问是否在指代「刚才那张图」（词表见 `src/shared/commands.py`）。

        Args:
            text: 用户文本

        Returns:
            True 表示文本提到图片/截图相关内容
        """
        return refers_to_image(text)

    async def _remember_image(self, session_key: str, context: str) -> None:
        """缓存会话最近一次的截图识别内容（10 分钟有效）。"""
        await self.image_cache.remember(session_key, context)

    async def _recall_image(self, session_key: str) -> str:
        """取会话最近一次截图内容；过期返回空串。"""
        return await self.image_cache.recall(session_key)

    def _looks_like_feedback(self, text: str) -> bool:
        """
        判断一条消息是否为反馈指令（词表见 `src/shared/commands.py`）。

        Args:
            text: 已剥离 @ 的文本

        Returns:
            True 表示应按反馈处理
        """
        spec = match_command(text)
        return spec is not None and spec.name == "feedback"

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

        negative = is_negative_feedback(text)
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

        # 负面文字反馈（没解决/答非所问等）→ 自动进审核队列
        if negative:
            self.enqueue_review_draft(record_id, reason=text[:40])

        reply = (
            "已标记为「未解决」，我们会持续跟进。" if negative
            else "已标记为「已解决」，谢谢反馈！"
        )
        await self._reply_plain(conversation_id, session_webhook, reply)

    def enqueue_review_draft(self, record_id: str, reason: str = "") -> None:
        """
        把一条被用户标「没解决」的问答送进补卡审核队列。

        桥接「用户反馈」与「审核队列」两条线：反馈落库后调用本方法，
        后台任务据问题生成骨架草稿，人工在看板补全/改卡。

        反馈分型：用户点/填的「没解决」统一按 low_relevance（答得不好、
        需改卡或补卡）入队；这是最高频、最该人工跟进的一类。

        Args:
            record_id: 问答记录 ID
            reason: 用户反馈原因（如「内容不完整」），写入草稿备注
        """
        draft_service = getattr(self, "draft_service", None)
        repo = getattr(self.qa_service, "question_repo", None)
        if draft_service is None or repo is None:
            return
        try:
            found = repo.find_by_id(record_id)
        except Exception as e:
            logger.warning("审核入队取记录失败 | record={} | error={}", record_id[:8], e)
            return
        if not found:
            return
        question, _answer = found
        text = (getattr(question, "text", "") or "").strip()
        if len(text) < 4:
            return

        # DraftService.generate 是 async，这里在后台任务里跑，不阻塞回复
        item = {"question": text, "count": 1, "no_match_reason": "low_relevance",
                "feedback_reason": reason}
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # 无运行中的事件循环（脚本/后台线程）：同步兜底
            asyncio.run(draft_service.generate([item]))
            logger.info("负面反馈已入审核队列（同步） | record={}", record_id[:8])
        else:
            asyncio.create_task(draft_service.generate([item]))
            logger.info("负面反馈已入审核队列（异步） | record={} | reason={}",
                        record_id[:8], reason or "-")

    def _looks_like_registration(self, text: str, at_users: list[dict]) -> bool:
        """
        判断一条消息是否为值班登记指令（词表见 `src/shared/commands.py`）。

        Args:
            text: 已剥离 @ 的消息文本
            at_users: 消息中 @ 的用户列表

        Returns:
            True 表示应按登记处理
        """
        spec = match_command(text, at_users=at_users)
        return spec is not None and spec.name == "duty_registration"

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
        with_card: bool = False,
    ) -> Answer:
        """
        未命中时 @ 今日值班人；所有回答统一追加反馈提示。

        反馈提示必须覆盖全部回复：success 也可能「答非所问 / 太简陋」，
        这类问题只有靠用户标「没用」才能被发现（见 evolution_service）。
        走卡片时用 👍/👎 按钮承载反馈，正文不再追加回文本指令。

        Args:
            answer: 原始回答
            at_ids: 待 @ 的用户 ID 列表（原地追加）
            at_names: 待 @ 的姓名列表（原地追加）
            with_card: 是否走卡片（有按钮时省略文本反馈提示）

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

            if not with_card:
                extra += (
                    "\n\n如果这个回答解决了你的问题，请 @我 回复「已解决」；"
                    "没解决可以回复「没用」。"
                )
        elif answer.status == AnswerStatus.SUCCESS and not with_card:
            # 成功回答只加一行轻量提示，不打扰阅读
            extra += "\n\n如果没解决问题，可以 @我 回复「没用」。"

        if not extra:
            return answer
        return answer.model_copy(update={"text": answer.text + extra})

    def _should_use_card(self, conversation_id: str, sender_staff_id: str) -> bool:
        """
        判断本轮是否用互动卡片回复。

        条件：注入了卡片客户端、客户端已启用、且能确定投放目标
        （群有 conversation_id / 单聊有 staffId）。

        Args:
            conversation_id: 会话 ID
            sender_staff_id: 发送人 staffId

        Returns:
            True 表示走卡片
        """
        if self.card_client is None:
            return False
        if not getattr(self.card_client, "enabled", False):
            return False
        return bool(conversation_id or sender_staff_id)

    async def _open_card(
        self,
        conversation_id: str,
        conversation_type: str,
        sender_staff_id: str,
        question_text: str,
        sender_nick: str = "",
    ) -> str:
        """
        投放一张「处理中」卡片（群聊投放时 @ 提问人）。

        Args:
            conversation_id: 会话 ID（群）
            conversation_type: "2"/"1"
            sender_staff_id: 提问人 staffId（群聊 @ 用；单聊接收人）
            question_text: 用户问题（作为卡片标题）
            sender_nick: 提问人昵称（@ 展示用）

        Returns:
            outTrackId；投放失败返回空串（调用方回退 markdown）
        """
        from uuid import uuid4

        if not sender_staff_id and conversation_type != "2":
            # 单聊缺 staffId 时无法投放到 IM_ROBOT
            return ""
        try:
            track = f"sdtqa-{uuid4().hex}"
            result = await self.card_client.create_and_deliver(
                conversation_id=conversation_id,
                conversation_type=conversation_type,
                sender_staff_id=sender_staff_id,
                question_text=question_text,
                out_track_id=track,
                # 群聊投放时 @ 提问人，触发真实提醒
                at_user_ids=[sender_staff_id] if (
                    conversation_type == "2" and sender_staff_id
                ) else None,
                at_nick=sender_nick,
                # 正文 @ 高亮登记：配合正文 <a atId=...>
                card_at_user_ids=[sender_staff_id] if sender_staff_id else None,
            )
            return result or ""
        except Exception as e:
            logger.warning("卡片投放失败，回退 markdown | error={}", str(e))
            return ""

    def _make_card_streamer(self, card_track: str):
        """
        构造流式回调：把可见增量按节流间隔刷新到卡片。

        使用时间节流而非每片都发，避免吐字很快时刷爆钉钉的卡片更新频率限制。

        Args:
            card_track: 卡片 outTrackId

        Returns:
            async 回调（接收当前可见全文）
        """
        state = {"last": 0.0, "text": ""}

        async def _stream(visible_text: str) -> None:
            if not visible_text or visible_text == state["text"]:
                return
            state["text"] = visible_text
            now = time.time()
            # 首段立即刷新，之后按 CARD_STREAM_INTERVAL 节流
            if state["last"] and now - state["last"] < settings.CARD_STREAM_INTERVAL:
                return
            state["last"] = now
            try:
                await self.card_client.stream_text(card_track, visible_text)
            except Exception as e:
                logger.warning("卡片流式刷新失败（忽略） | error={}", str(e))

        return _stream

    async def _finish_card(
        self,
        card_track: str,
        answer: Answer,
        question_text: str = "",
        sender_nick: str = "",
        sender_staff_id: str = "",
    ) -> bool:
        """
        把最终回答写入卡片并挂反馈按钮。

        卡片完结失败返回 False，调用方回退到整段 markdown 发送。

        Args:
            card_track: 卡片 outTrackId
            answer: 最终回答
            question_text: 用户原始问题（卡片正文首行引用）
            sender_nick: 提问人昵称（卡片正文展示「答疑对象」）
            sender_staff_id: 提问人 staffId（正文 @ 高亮用）

        Returns:
            True 表示卡片已成功完结
        """
        try:
            text = self._format_card_content(
                answer, question_text, sender_nick, sender_staff_id,
            )
            await self.card_client.finish(
                card_track, text, record_id=answer.id, title=settings.CARD_TITLE,
            )
            logger.debug("卡片已完结 | track={} | record={}", card_track[:20], answer.id[:8])
            return True
        except Exception as e:
            logger.warning("卡片完结失败，回退 markdown | error={}", str(e))
            return False

    async def _send_duty_reminder(
        self,
        conversation_id: str,
        session_webhook: str,
        at_user_ids: list[str],
        at_names: list[str],
    ) -> None:
        """
        卡片无法 @ 人时，补一条简短文本提醒值班人接手。

        Args:
            conversation_id: 会话 ID
            session_webhook: 回调 webhook
            at_user_ids: 待 @ 的值班人 staffId
            at_names: 对应姓名
        """
        if not at_user_ids:
            return
        text = "这条问题暂时没找到答案，请值班同事协助看一下。"
        try:
            if session_webhook:
                await self.sender.reply_markdown_via_webhook(
                    webhook_url=session_webhook,
                    title="值班提醒",
                    text=text,
                    at_user_ids=at_user_ids,
                    at_names=at_names or None,
                )
            else:
                await self.sender.send_markdown(
                    conversation_id=conversation_id,
                    title="值班提醒",
                    text=text,
                    at_user_ids=at_user_ids,
                    at_names=at_names or None,
                )
        except Exception as e:
            logger.warning("值班提醒发送失败 | error={}", str(e))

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
        格式化回答内容（markdown 文本回复用）。

        群里的用户只关心答案本身，不展示命中了哪些知识卡，
        只在末尾附一句免责声明。若 LLM 已自行输出来源/免责声明，
        先清理再统一追加。

        Args:
            answer: 回答对象

        Returns:
            格式化后的 Markdown 文本
        """
        text = self._clean_answer_text(answer.text)
        refs = format_reference_markdown(answer.reference_links or [])
        return f"{text}{refs}{DISCLAIMER_MESSAGE}"

    @staticmethod
    def _clean_answer_text(raw: str) -> str:
        """
        清理回答正文中的套话（来源 / 免责声明），保留正文。

        Args:
            raw: 回答原文

        Returns:
            清理后的正文
        """
        text = (raw or "").rstrip()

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
        return text.rstrip()

    def _format_card_content(
        self,
        answer: Answer,
        question_text: str = "",
        sender_nick: str = "",
        sender_staff_id: str = "",
    ) -> str:
        """
        组装卡片正文：顶部引用提问人 + 问题，正文结构化排版。

        参考原生 AI 助理卡片：先 1 行 @提问人 + 一行问题引用，再给正文。
        正文做轻量美化——编号条目加粗小标题、菜单路径/关键动作加粗、
        条目之间留空行，避免一大段平铺导致「一横幅」的凌乱观感。

        Args:
            answer: 回答对象
            question_text: 用户原问题
            sender_nick: 提问人昵称
            sender_staff_id: 提问人 staffId（正文 @ 高亮用）

        Returns:
            卡片 Markdown 正文
        """
        body = self._clean_answer_text(answer.text)
        body = self._beautify_answer_markdown(body)
        # 参考资料放正文之后、按钮之前；卡片 Markdown 支持 [文字](链接)。
        body = f"{body}{format_reference_markdown(answer.reference_links or [])}"

        lines: list[str] = []
        nick = (sender_nick or "").strip()
        if nick:
            # 正文 @ 高亮：需配合投放的 cardAtUserIds；userId 缺失时退回加粗
            if sender_staff_id:
                lines.append(f'<a atId="{sender_staff_id}">{nick}</a>')
            else:
                lines.append(f"**@{nick}**")
        if question_text and question_text.strip():
            q = question_text.strip()
            if len(q) > 80:
                q = q[:78] + "…"
            lines.append(f"> {q}")
        if lines:
            lines.append("")
        lines.append(body)
        return "\n".join(lines).strip()

    @staticmethod
    def _beautify_answer_markdown(text: str) -> str:
        """
        轻量美化回答 Markdown（不改变语义，只调排版/加粗）。

        规则：
        1. 编号/项目条目「1. xxx：yyy」→ 加粗冒号前的小标题：``1. **xxx**：yyy``
        2. 条目之间补空行，避免挤成一坨
        3. 结构符号「→」两侧统一空格，路径更易读
        4. 三级以上空行压缩为两个换行

        Args:
            text: 原始回答正文

        Returns:
            美化后的 Markdown
        """
        import re as _re

        if not text:
            return ""
        lines = text.split("\n")
        out: list[str] = []
        list_re = _re.compile(r"^(\s*)(\d+[.、)]|[-*•])\s*(.+)$")
        # 独立短加粗行（如「**关键限制**：」）视为小标题段落
        heading_re = _re.compile(r"^\s*\*\*([^*]{2,20})\*\*[：:]?\s*$")
        for raw in lines:
            line = raw.rstrip()
            if not line.strip():
                out.append("")
                continue

            # 小标题：`**xxx**` 独占一行 → 去掉尾随冒号，前后留空行做层级
            hm = heading_re.match(line)
            if hm:
                title = hm.group(1).strip()
                if out and out[-1].strip():
                    out.append("")
                out.append(f"**{title}**")
                out.append("")
                continue

            m = list_re.match(line)
            if m:
                indent, bullet, content = m.group(1), m.group(2), m.group(3)
                # 冒号前的小标题加粗（仅当尚未加粗、且标题较短）
                if "**" not in content:
                    for sep in ("：", ":"):
                        idx = content.find(sep)
                        if 0 < idx <= 14:
                            head = content[:idx].strip()
                            tail = content[idx + 1:].strip()
                            if head and not head.startswith(("http", "《")):
                                content = f"**{head}**{'：' if sep == '：' else ':'}{tail}"
                            break
                line = f"{indent}{bullet} {content}"
                # 同层级条目之间留空行（避免列表贴在一起）
                if out and out[-1].strip():
                    out.append("")
                out.append(line)
                continue
            # 路径箭头统一间距
            line = _re.sub(r"\s*→\s*", " → ", line)
            out.append(line)

        # 压缩连续空行，最多一个
        result: list[str] = []
        blank = 0
        for line in out:
            if line.strip() == "":
                blank += 1
                if blank > 1:
                    continue
            else:
                blank = 0
            result.append(line)
        return "\n".join(result).strip()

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

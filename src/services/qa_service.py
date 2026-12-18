"""问答服务模块。

本模块实现了问答服务的核心业务编排逻辑，串联 RAG 检索、LLM 生成、
问题分类、日志记录等流程，对外提供统一的问答接口。

主要类:
- QAService: 问答服务主类，编排完整的问答流程

典型用法:
    >>> from src.services.qa_service import QAService
    >>> from src.llm.client import OllamaClient
    >>> from src.rag.pipeline import RAGPipeline
    >>> from src.infrastructure.repositories.question_repo import SQLiteQuestionRepository
    >>> service = QAService(llm=llm_client, rag_pipeline=pipeline, question_repo=repo)
    >>> answer = await service.ask("如何创建订单?", "conv_123")
    >>> print(answer.text)
"""

import asyncio
import json
import re
import time
from collections import OrderedDict
from typing import Any, Protocol
from uuid import uuid4

from loguru import logger

from src.analyzer.classifier import greeting_reply
from src.config import settings
from src.domain.enums import AnswerStatus, QuestionCategory
from src.domain.exceptions import (
    KnowledgeNotFoundError,
    LLMServiceError,
    QuestionProcessingError,
    RetrievalStageError,
)
from src.domain.models import Answer, Message, Question
from src.domain.ports import LLMClient, GenerateOptions
from src.rag.pipeline import RAGPipeline, RAGResult
from src.rag.query_rewrite import QueryRewriter
from src.rag.thresholds import dense_confirm_threshold
from src.shared.commands import clarify_missing_context
from src.shared.metrics import inc, observe
from src.shared.utils import strip_think_tags
from src.services.answer_grounding import verify_grounding_primary
# 判定口径集中在 src.services.decision（纯函数），这里只是导入引用。
from src.services.decision import (
    calculate_confidence,
    is_low_relevance,
    is_refusal,
    verdict_refusal,
)
from src.services.source_links import reference_links


def _visible_text(raw: str) -> str:
    """
    把累计的流式文本转成「用户可见部分」。

    思考模型会先输出 <think>...</think>：已完成块整段去掉，尚未闭合的
    块（只有开始标签）也裁掉——避免思考过程在卡片上闪出来。
    拒答标记 [[NOKB]] 是控制信号，流式展示时也要剔除，不能让它在卡片上
    闪一下再消失（最终文本由 verdict_refusal 剥离）。

    Args:
        raw: 累计原始文本

    Returns:
        去掉 think 块与拒答标记后的可见文本
    """
    if not raw:
        return ""
    text = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL)
    open_idx = text.find("<think>")
    if open_idx >= 0:
        text = text[:open_idx]
    # 标记可能尚未输出完整，前缀也一并裁掉
    text = re.sub(r"\[\[N(?:O(?:K(?:B)?)?)?\]?\]?", "", text)
    return text


async def _safe_emit(on_chunk: Any, text: str) -> None:
    """
    安全回调流式增量：回调异常只记日志，绝不影响生成主流程。

    Args:
        on_chunk: 异步回调
        text: 当前可见全文
    """
    try:
        result = on_chunk(text)
        if asyncio.iscoroutine(result):
            await result
    except Exception as e:
        logger.warning("流式回调失败（忽略） | error={}", str(e))


# ============================================================================
# 可选依赖的 Protocol 定义
# ============================================================================

def _usable_entry(page_path: str | None) -> str:
    """
    判断 page_path 能否给业务人员看。

    知识卡填的是中文菜单层级（如「订单管理 → 新建订单」）可直接展示；
    代码解析来的 URL/前端路由业务人员看不懂，过滤掉。

    Args:
        page_path: 知识条目的 page_path

    Returns:
        可展示的菜单路径；不可用时返回空串
    """
    if not page_path:
        return ""
    value = page_path.strip()
    if not value or value.startswith(("/", "http://", "https://")):
        return ""
    return value


class Classifier(Protocol):
    """问题分类器接口（可选依赖）

    用于对问题进行分类。实现类可以来自 analyzer/classifier.py。
    """

    async def classify(self, question: str) -> QuestionCategory:
        """
        对问题进行分类

        Args:
            question: 问题文本

        Returns:
            问题分类
        """
        ...


class SessionManager(Protocol):
    """会话管理器接口（可选依赖）

    用于维护对话上下文历史。实现类可以来自 bot/session.py。
    方法为异步：生产后端是 Redis，需 await。
    """

    async def get_history(self, conversation_id: str) -> list[Message]:
        """
        获取指定会话的对话历史

        Args:
            conversation_id: 会话 ID

        Returns:
            消息列表
        """
        ...


# ============================================================================
# QAService
# ============================================================================

class QAService:
    """
    问答服务类。

    负责编排完整的问答流程，包括:
    1. 获取会话上下文（可选）
    2. 问题分类（可选）
    3. RAG 检索相关知识
    4. 组装 Prompt（内置于 RAG 管道中）
    5. 调用 LLM 生成答案
    6. 回答后处理（格式化、引用标注）
    7. 记录问答日志

    不同问题分类使用不同的生成策略:
    - 标准操作类 (operation_guide): temperature=0.3
    - 灵活推理类 (process_inquiry, anomaly_troubleshoot): temperature=0.3
    - 其他 (general): 使用灵活推理策略

    两类温度默认都是 0.3：业务问答以事实为主，不需要创造性，
    高温会让小模型把知识库规则「自由发挥」成大致方向。仅保留
    两个参数是为了允许按场景单独调整。

    Attributes:
        llm: LLM 客户端，用于生成答案
        rag_pipeline: RAG 管道，用于检索知识
        question_repo: 问题仓储，用于保存问答记录
        classifier: 问题分类器（可选）
        session_manager: 会话管理器（可选）
        standard_temperature: 标准操作类的生成温度
        flexible_temperature: 灵活推理类的生成温度

    Example:
        >>> service = QAService(llm=llm_client, rag_pipeline=pipeline, question_repo=repo)
        >>> answer = await service.ask("如何创建订单?", "conv_123")
        >>> print(answer.text)
        '创建订单的步骤如下...'
        >>> print(answer.confidence)
        0.85

    Note:
        - 标准操作类问题使用 temperature=0.3，确保回答准确
        - 灵活推理类默认同为 0.3（事实问答不需要创造性）
        - 处理时间通常 < 30 秒

    See Also:
        - RAGPipeline: RAG 检索管道
        - ContextAssembler: 上下文组装器
    """

    def __init__(
        self,
        llm: LLMClient,
        rag_pipeline: RAGPipeline,
        question_repo: Any,
        classifier: Classifier | None = None,
        session_manager: SessionManager | None = None,
        standard_temperature: float | None = None,
        flexible_temperature: float | None = None,
        provider_manager: Any | None = None,
        query_rewriter: QueryRewriter | None = None,
    ):
        """
        初始化问答服务。

        Args:
            llm: LLM 客户端实例
            rag_pipeline: RAG 管道实例
            question_repo: 问题仓储实例
            classifier: 问题分类器（可选，未提供则跳过分类）
            session_manager: 会话管理器（可选，未提供则不使用对话历史）
            standard_temperature: 标准操作类温度，默认从配置读取
            flexible_temperature: 灵活推理类温度，默认从配置读取
            provider_manager: LLM 供应商管理器（可选）。传入后每次问答取
                当前 provider 的客户端，实现运行时切换。
            query_rewriter: 追问改写器（可选）。未提供时按 provider_manager
                构造默认实例；两者都无则不做改写。
        """
        self.llm = llm
        self.rag_pipeline = rag_pipeline
        self.provider_manager = provider_manager
        self.question_repo = question_repo
        self.classifier = classifier
        self.session_manager = session_manager
        self.query_rewriter = query_rewriter or QueryRewriter(provider_manager=provider_manager)
        self.standard_temperature = (
            standard_temperature
            if standard_temperature is not None
            else settings.LLM_TEMPERATURE_STANDARD
        )
        self.flexible_temperature = (
            flexible_temperature
            if flexible_temperature is not None
            else settings.LLM_TEMPERATURE_FLEXIBLE
        )
        # 答案缓存：归一化问题 → (expires_at, Answer 快照)。仅内存 LRU；
        # 键含 provider/集合版本，重建索引或切 provider 后自然失效。
        self._answer_cache: OrderedDict[tuple, tuple[float, dict]] = OrderedDict()
        logger.info(
            "QAService 初始化 | standard_temp={} | flexible_temp={} | classifier={} | session={} | rewrite={}",
            self.standard_temperature,
            self.flexible_temperature,
            type(classifier).__name__ if classifier else None,
            type(session_manager).__name__ if session_manager else None,
            self.query_rewriter.is_enabled(),
        )

    async def ask(
        self,
        question_text: str,
        conversation_id: str,
        sender_id: str = "",
        history: list[Message] | None = None,
        category: QuestionCategory | None = None,
        temperature: float | None = None,
        session_key: str | None = None,
        image_context: str = "",
        on_chunk: "Any | None" = None,
    ) -> Answer:
        """
        处理用户问题并生成答案。

        完整的处理流程:
        1. 验证问题文本
        2. 获取会话上下文（从 session_manager 或参数获取）
        3. 问题分类（如果未提供且分类器可用）
        4. RAG 检索相关知识
        5. 组装 Prompt（内置于 RAG 管道中）
        6. 调用 LLM 生成答案
        7. 后处理（格式化、引用标注）
        8. 记录问答日志

        Args:
            question_text: 用户问题文本，不能为空
            conversation_id: 会话 ID，用于维护上下文
            sender_id: 发送人 ID
            history: 对话历史（可选，优先级高于 session_manager）
            category: 问题分类，如果为 None 则自动分类
            temperature: LLM 生成温度，如果为 None 则根据分类自动选择
            session_key: 会话键，用于取对话历史。群聊中应按「群+发送人」
                隔离，由调用方构造；为 None 时退回 conversation_id
            image_context: 截图识别出的文字描述（用户随消息发图时提供）
            on_chunk: 流式回调（可选）。传入后生成走流式，每个增量片段
                都会回调（已过滤 <think> 内容）。回调异常不影响主流程；
                流式失败自动回退非流式生成。

        Returns:
            Answer: 生成的答案对象，包含答案文本、引用来源、置信度等

        Raises:
            QuestionProcessingError: 问题文本为空或处理过程中发生严重错误
        """
        start_time = time.time()

        # ── 1. 验证问题 ──
        if not question_text or not question_text.strip():
            raise QuestionProcessingError("问题文本不能为空")

        question_text = question_text.strip()
        if len(question_text) > 2000:
            raise QuestionProcessingError("问题文本过长（最大 2000 字符）")

        # ── 2. 创建 Question 对象 ──
        question = Question(
            text=question_text,
            sender_id=sender_id or "unknown",
            conversation_id=conversation_id,
            image_context=image_context or "",
        )

        # ── 3. 获取对话历史 ──
        # session_key 让群聊按人隔离；未提供时退回 conversation_id（单聊/API 调用）
        key = session_key or conversation_id
        if history is None and self.session_manager is not None:
            try:
                history = await self.session_manager.get_history(key)
            except Exception as e:
                logger.warning("获取对话历史失败 | error={}", str(e))
                history = None

        # ── 4. 问题分类 ──
        if category is None:
            category = await self._classify_question(question_text)

        if category is not None:
            question = question.set_category(category)

        # ── 5. 确定生成温度 ──
        effective_temperature = temperature if temperature is not None else self._get_temperature(category)

        # ── 5.1 答案缓存：重复问题直接复用上次结果 ──
        # 仅当不带截图、无历史追问、无流式回调时启用：缓存答案是一次
        # 完整生成的快照（含 sources/reference_links/status/trace），复用
        # 时重新落库一条记录并标记 cache_hit，不重复检索与生成。
        cache_key = self._answer_cache_key(question_text, category, history, image_context, on_chunk)
        if cache_key is not None:
            cached = self._answer_cache_get(cache_key)
            if cached is not None:
                logger.info("答案缓存命中 | question={}", question_text[:40])
                if on_chunk is not None:
                    # 流式调用命中缓存：一次性把全文回给卡片（卡片首帧即终稿）
                    await _safe_emit(on_chunk, cached.get("text", ""))
                return await self._answer_from_cache(
                    question, cached, category, start_time
                )

        logger.info(
            "收到问题 | sender={} | text={} | category={} | temperature={}",
            sender_id,
            question_text[:50],
            category.value if category else None,
            effective_temperature,
        )

        # ── 6. RAG 检索 + LLM 生成 ──
        # 问候/致谢直接回模板：这类消息走检索必然「未找到资料」，用户说句
        # 「谢谢」却收到一段「没找到资料」很伤体验。带截图时不短路——用户
        # 的寒暄可能是在描述截图语境，交给正常链路更稳妥。
        if not image_context.strip():
            greeting = greeting_reply(question_text)
            if greeting:
                logger.info("问候短路 | question={}", question_text[:30])
                answer = Answer(
                    id=str(uuid4()),
                    question_id=question.id,
                    text=greeting,
                    sources=[],
                    confidence=0.0,
                    category=QuestionCategory.GENERAL,
                    status=AnswerStatus.SUCCESS,
                    no_match_reason="",
                )
                await self._save_record(question, answer)
                self._record_answer_metrics(answer, start_time)
                return answer

        try:
            # 指代类提问但缺上下文（「这是什么报错」「图片里什么提示」却
            # 没带截图/报错原文）：库里上没有报错串，硬检索必然抓一张无关卡
            # 编答案。这类必须澄清，不能答。实测未加此拦截时，真实集里
            # 5 条此类输入 100% 被误确认。
            clarify = self._needs_clarification(question, history)
            if clarify:
                logger.info("缺上下文需澄清 | question={}", question_text[:50])
                answer = self._create_clarify_answer(question, clarify)
                await self._answer_cache_store(cache_key, answer, category)
                await self._save_record(question, answer)
                self._record_answer_metrics(answer, start_time)
                return answer

            # RAG 检索 + 生成：整段套总超时。各环节虽各有超时，但没有总
            # deadline 时一次问答最坏可占用 worker 数分钟，打满后队列丢消息。
            # 超时后：已检索到知识 → 降级返回原文；检索前超时 → 返回超时提示。
            rag_result = None
            try:
                async with asyncio.timeout(settings.QA_TOTAL_TIMEOUT):
                    # RAG 检索
                    rag_result = await self._retrieve(question, history, category)

                    # LLM 生成。模型不可用（限流/OOM/超时）时降级：直接把检索到的
                    # 知识卡原文 + 来源返回给用户，而不是一句「服务繁忙」让人空手而归。
                    # 传入 on_chunk 时走流式（卡片逐段刷新），失败自动回退非流式。
                    degraded = False
                    try:
                        answer_text = await self._generate(
                            rag_result.prompt, category, effective_temperature,
                            on_chunk=on_chunk,
                        )
                    except (LLMServiceError, asyncio.TimeoutError) as e:
                        logger.error(
                            "LLM 生成失败，降级返回检索原文 | question_id={} | error={}",
                            question.id, str(e),
                        )
                        inc("sdt_llm_errors_total", {"stage": "generate"})
                        inc("sdt_llm_degraded_total")
                        answer = self._build_degrade_answer(question, rag_result, category)
                        degraded = True
            except TimeoutError:
                # 总超时：没有检索结果就报超时；已有结果则降级返回原文。
                logger.error(
                    "问答总超时 | question_id={} | timeout={}s | has_docs={}",
                    question.id, settings.QA_TOTAL_TIMEOUT,
                    bool(rag_result and rag_result.documents),
                )
                inc("sdt_qa_timeout_total", None)
                if rag_result is not None and rag_result.documents:
                    answer = self._build_degrade_answer(question, rag_result, category)
                    await self._save_record(question, answer)
                    self._record_answer_metrics(answer, start_time)
                    return answer
                answer = self._create_error_answer(question, "回答超时，请稍后再试")
                await self._save_record(question, answer)
                self._record_answer_metrics(answer, start_time)
                return answer

            if degraded:
                # 已构造降级回答，跳过正常后处理，直接进入落库
                await self._save_record(question, answer)
                latency = time.time() - start_time
                logger.info(
                    "问答完成（降级）| status={} | latency={:.1f}s | sources={}",
                    answer.status.value, latency, len(answer.sources),
                )
                self._record_answer_metrics(answer, start_time)
                return answer

            # 后处理
            answer_text = self._post_process(answer_text, rag_result)

            # 拒答判定（结构化标记优先，话术兜底）：先剥离 [[NOKB]]，
            # 它只是模型与后处理之间的控制信号，绝不能出现在用户看到的答案里。
            # 有截图仅检索为空时答案来自截图本身，「没资料」是模型误判，
            # 保持 SUCCESS 避免冤 @ 值班人，因此忽略标记。
            has_image_only = (
                bool(getattr(question, "image_context", "").strip())
                and not rag_result.documents
            )
            verdict = verdict_refusal(answer_text)
            answer_text = verdict.text
            is_refusal = verdict.is_refusal and not has_image_only
            # 接地校验（句子级回链）：答案里的字段名/UI 名/菜单路径/带单位数字
            # 若在喂给模型的资料里找不到出处，判定为可能编造。命中时**不删答案**，
            # 而是在末尾显式标注「资料中未提到：…」——既不掩盖已答部分，也不让
            # 编造值当作事实输出。明细写 trace，供事后统计与调参。
            grounding_unsupported, grounding_cross_card = self._check_grounding(
                answer_text, rag_result
            )
            if grounding_unsupported:
                answer_text = self._append_grounding_note(
                    answer_text, grounding_unsupported
                )

            # 相关性判定：sources 为空、或首卡未经规则确认相关（相关性为 0），
            # 说明检索没真正命中相关卡，答案可能泛化/答非所问，不能算成功。
            # 有截图按截图作答属于例外（答案来源不是知识库）。
            low_relevance = not has_image_only and self._is_low_relevance(rag_result)

            if is_refusal:
                status = AnswerStatus.NO_MATCH
            elif low_relevance:
                status = AnswerStatus.NO_MATCH
            else:
                status = AnswerStatus.SUCCESS

            confidence = (
                0.0 if status == AnswerStatus.NO_MATCH
                else self._calculate_confidence(rag_result, category)
            )

            # 构建 Answer
            answer = Answer(
                id=str(uuid4()),
                question_id=question.id,
                text=answer_text,
                sources=rag_result.sources,
                # 仅成功作答时给资料入口；未命中/低相关的候选卡不该当作依据外链。
                reference_links=(
                    reference_links(rag_result.documents, limit=2)
                    if status == AnswerStatus.SUCCESS else []
                ),
                confidence=confidence,
                category=category or QuestionCategory.GENERAL,
                status=status,
                # 未命中分型：
                # - refusal：检索命中相关卡却被拒答（提示词误伤，可救回）
                # - low_relevance：检索到候选但未确认相关（换卡/调检索更对症）
                # - gap：检索完全无结果（真缺知识）
                no_match_reason=(
                    (
                        "refusal" if is_refusal
                        else "low_relevance" if low_relevance
                        else "gap"
                    )
                    if status == AnswerStatus.NO_MATCH else ""
                ),
                # 分阶段检索记录：记录 dense/sparse/rrf/rerank/prompt 各步候选，
                # 便于事后定位「正确的卡在哪一步被丢」。
                retrieval_trace=(
                    rag_result.trace.to_dict() if rag_result.trace else {}
                ),
                # 实际 Prompt 正文单独存（不塞进 trace，避免同一份内容存两遍）。
                prompt_text=rag_result.prompt or "",
            )
            # 判定结果回填 trace，便于按「最终状态」筛诊断样本
            if answer.retrieval_trace:
                answer.retrieval_trace["status"] = status.value
                answer.retrieval_trace["no_match_reason"] = answer.no_match_reason
                if grounding_unsupported:
                    answer.retrieval_trace["grounding_unsupported"] = grounding_unsupported
                if grounding_cross_card:
                    answer.retrieval_trace["grounding_cross_card"] = grounding_cross_card
                if answer.reference_links:
                    answer.retrieval_trace["reference_links"] = answer.reference_links

            # R11：未命中时展示最接近的卡标题（「你是不是想问…」），
            # 用户感知的「找不到」往往来自回答空泛，给出相近方向能自助解决。
            if status == AnswerStatus.NO_MATCH and answer.no_match_reason != "clarify":
                answer = self._attach_similar_titles(answer, rag_result)

        except asyncio.TimeoutError as e:
            logger.error("问题处理超时 | question_id={}", question.id)
            answer = self._create_error_answer(question, "回答超时，请稍后再试")
            raise QuestionProcessingError("回答超时") from e

        except KnowledgeNotFoundError:
            # 知识未找到时，生成友好的提示回复，而非抛出异常
            answer = self._create_no_match_answer(question, category)

        except RetrievalStageError as e:
            # 检索基础设施故障（embedding/向量库不可用）：不是「缺知识」，
            # 不能记 gap，也不能触发补卡；返回 ERROR 让用户稍后重试。
            logger.error(
                "检索阶段故障 | question_id={} | stage={} | error={}",
                question.id, e.stage, e.cause,
            )
            answer = self._create_error_answer(
                question, "知识检索服务暂时不可用，请稍后再试"
            )

        except LLMServiceError as e:
            logger.error("LLM 服务错误 | question_id={} | error={}", question.id, str(e))
            inc("sdt_llm_errors_total", {"stage": "service"})
            answer = self._create_error_answer(question, "服务繁忙，请稍后再试")

        except Exception as e:
            logger.error("问题处理异常 | question_id={} | error={}", question.id, str(e))
            answer = self._create_error_answer(question, "暂时无法回答，请稍后再试")

        # ── 7. 记录问答日志 ──
        await self._save_record(question, answer)

        latency = time.time() - start_time
        logger.info(
            "问答完成 | status={} | confidence={:.2f} | latency={:.1f}s | sources={}",
            answer.status.value,
            answer.confidence,
            latency,
            len(answer.sources),
        )

        # 埋点：总耗时 + 状态分布 + 未命中分型（标签基数受控）
        self._record_answer_metrics(answer, start_time)
        # 只有成功/明确未命中的完整回答才进缓存；错误答案绝不缓存
        if answer.status in (AnswerStatus.SUCCESS, AnswerStatus.NO_MATCH):
            await self._answer_cache_store(cache_key, answer, category)

        return answer

    @staticmethod
    def _record_answer_metrics(answer: Answer, start_time: float) -> None:
        """
        记录一次问答的结果埋点。

        Args:
            answer: 最终答案
            start_time: 本次问答开始的时间戳（time.time）
        """
        observe("sdt_qa_seconds", time.time() - start_time)
        inc("sdt_qa_answers_total", {"status": answer.status.value})
        if answer.no_match_reason:
            inc("sdt_qa_no_match_total", {"reason": answer.no_match_reason})

    # ── 答案缓存 ─────────────────────────────────────────
    def _answer_cache_provider(self) -> str:
        """当前生效的 provider 名（未知时用空串，只做键成分）。"""
        if self.provider_manager is not None:
            try:
                return str(self.provider_manager.current or "")
            except Exception:  # noqa: BLE001 —— 缓存键降级，不影响主流程
                return ""
        return type(self.llm).__name__

    def _answer_cache_collection(self) -> str:
        """当前生效的集合名（蓝绿切换后缓存键随之变化）。"""
        try:
            from src.llm.factory import collection_for

            return collection_for(self._answer_cache_provider() or "local")
        except Exception:  # noqa: BLE001
            return ""

    def _answer_cache_key(
        self,
        question_text: str,
        category: Any,
        history: list[Message] | None,
        image_context: str,
        on_chunk: Any,
    ) -> tuple | None:
        """
        计算答案缓存键；返回 None 表示本次不参与缓存。

        不缓存的情况：带截图、有历史追问（答案依赖上下文）、配置关闭。
        流式回调（on_chunk）不排除：命中缓存时直接把缓存全文一次性回调
        给卡片，用户仍能拿到完整答案。
        """
        if not settings.QA_ANSWER_CACHE_ENABLED:
            return None
        if image_context and image_context.strip():
            return None
        if history:
            return None
        norm = "".join((question_text or "").split()).strip("?？。.！!，,;；:：").lower()
        if not norm:
            return None
        return (
            norm,
            self._answer_cache_provider(),
            self._answer_cache_collection(),
            str(category or ""),
        )

    def _answer_cache_get(self, key: tuple) -> dict | None:
        """取缓存（过期自动淘汰）。"""
        item = self._answer_cache.get(key)
        if not item:
            return None
        expires_at, payload = item
        if time.time() > expires_at:
            self._answer_cache.pop(key, None)
            return None
        self._answer_cache.move_to_end(key)
        return payload

    async def _answer_cache_store(
        self, key: tuple | None, answer: Answer, category: Any,
    ) -> None:
        """写入缓存（LRU + TTL）。答案里的文本与来源全量快照。"""
        if key is None:
            return
        payload = {
            "text": answer.text,
            "sources": list(answer.sources or []),
            "reference_links": list(answer.reference_links or []),
            "confidence": float(answer.confidence),
            "status": answer.status.value,
            "no_match_reason": answer.no_match_reason or "",
            "category": (answer.category.value if answer.category else str(category or "")),
            "retrieval_trace": dict(answer.retrieval_trace or {}),
            "prompt_text": getattr(answer, "prompt_text", "") or "",
        }
        ttl = max(int(settings.QA_ANSWER_CACHE_TTL), 1)
        self._answer_cache[key] = (time.time() + ttl, payload)
        self._answer_cache.move_to_end(key)
        max_size = max(int(settings.QA_ANSWER_CACHE_SIZE), 1)
        while len(self._answer_cache) > max_size:
            self._answer_cache.popitem(last=False)

    async def _answer_from_cache(
        self,
        question: Question,
        payload: dict,
        category: QuestionCategory | None,
        start_time: float,
    ) -> Answer:
        """把缓存快照还原成 Answer 并重新落库（trace 记 cache_hit）。"""
        trace = dict(payload.get("retrieval_trace") or {})
        trace["cache_hit"] = True
        try:
            st = AnswerStatus(payload.get("status") or AnswerStatus.SUCCESS.value)
        except ValueError:
            st = AnswerStatus.SUCCESS
        try:
            cat = QuestionCategory(payload.get("category") or "")
        except ValueError:
            cat = category or QuestionCategory.GENERAL
        answer = Answer(
            id=str(uuid4()),
            question_id=question.id,
            text=payload.get("text", ""),
            sources=list(payload.get("sources") or []),
            reference_links=list(payload.get("reference_links") or []),
            confidence=float(payload.get("confidence", 0.0)),
            category=cat,
            status=st,
            no_match_reason=payload.get("no_match_reason", ""),
            retrieval_trace=trace,
            prompt_text=payload.get("prompt_text", ""),
        )
        await self._save_record(question, answer)
        self._record_answer_metrics(answer, start_time)
        return answer

    async def _classify_question(self, question_text: str) -> QuestionCategory | None:
        """
        对问题进行分类。

        如果配置了分类器则调用分类器，否则返回 None。

        Args:
            question_text: 问题文本

        Returns:
            问题分类，无法分类时返回 None
        """
        if self.classifier is None:
            return None

        try:
            category = await self.classifier.classify(question_text)
            logger.info(
                "问题分类 | category={} | text={}",
                category.value,
                question_text[:30],
            )
            return category
        except Exception as e:
            logger.warning("问题分类失败，使用默认分类 | error={}", str(e))
            return None

    def _needs_clarification(
        self,
        question: Question,
        history: list[Message] | None,
    ) -> str:
        """
        判断问题是否因缺少必要上下文而无法作答，需要先澄清。

        典型场景（真实线上高频）：
        - 「这是什么报错」「图片里的提示什么」——但没带截图，
          也没有可复用的最近截图；
        - 「帮忙看下什么情况」——没提现象。

        返回非空字符串表示需要澄清，内容为缺失的上下文描述。

        Args:
            question: 问题对象
            history: 对话历史（能提供上下文时不需要澄清）

        Returns:
            缺失上下文的描述；无需澄清时返回空字符串
        """
        text = (question.text or "").strip()
        if not text:
            return ""

        # 已有截图内容 → 不澄清，直接按截图答
        if getattr(question, "image_context", "").strip():
            return ""

        # 词表与匹配逻辑集中在 src/shared/commands.py，与 handler 共用同一份，
        # 避免「图片指代词」等在两处各写一份导致漂移。
        return clarify_missing_context(text)

    def _create_clarify_answer(self, question: Question, missing: str) -> Answer:
        """
        生成「需要补充信息」的回复（不算未命中，但要引导用户补上下文）。

        Args:
            question: 问题对象
            missing: 缺失上下文的描述

        Returns:
            状态为 NO_MATCH 的澄清 Answer
        """
        text = (
            "要帮你定位这个问题，还需要一点信息：\n"
            f"- {missing}\n\n"
            "有了截图或报错原文，我能直接告诉你是什么原因、怎么处理。"
        )
        return Answer(
            id=str(uuid4()),
            question_id=question.id,
            text=text,
            sources=[],
            confidence=0.0,
            category=QuestionCategory.GENERAL,
            status=AnswerStatus.NO_MATCH,
            no_match_reason="clarify",
        )

    def _build_degrade_answer(
        self,
        question: Question,
        rag_result: RAGResult,
        category: QuestionCategory | None,
    ) -> Answer:
        """
        LLM 不可用时，把检索到的知识卡原文直接返回给用户。

        比「服务繁忙」更有用：用户至少能拿到正确卡片里的原文和入口，
        自己对照操作。多卡时按「主要依据」先列首卡，其余作补充简列。

        Args:
            question: 问题对象
            rag_result: 已完成的检索结果
            category: 问题分类

        Returns:
            状态为 SUCCESS、带来源的降级 Answer
        """
        docs = rag_result.documents or []
        head = docs[0]

        lines = ["⚠️ 智能解答暂时不可用，先把知识库里最相关的内容给你：", ""]
        lines.append(f"【{head.title}】")
        # content 由 to_knowledge_item 拼成「one_liner + body」，已包含一句话结论，
        # 不再单独追加 one_liner，避免重复。
        body = (head.content or "").strip()
        if body:
            lines.append(body)
        # 命中的 detail 块优先补进来（长知识的细节在这）
        for part in (head.detail_hits or []):
            if part and part not in body:
                lines.append(part)
        entry = _usable_entry(head.page_path)
        if entry:
            lines.append(f"\n入口: {entry}")

        # 其余候选只列标题，帮用户定位
        others = [d.title.strip() for d in docs[1:3] if d.title and d.title.strip()]
        if others:
            lines.append("\n其他相关：" + "、".join(others))

        trace = rag_result.trace.to_dict() if rag_result.trace else {}
        trace["degraded"] = True
        return Answer(
            id=str(uuid4()),
            question_id=question.id,
            text="\n".join(lines).strip(),
            sources=rag_result.sources,
            reference_links=reference_links(docs, limit=2),
            confidence=0.0,
            category=category or QuestionCategory.GENERAL,
            status=AnswerStatus.SUCCESS,
            no_match_reason="",
            retrieval_trace=trace,
            prompt_text=rag_result.prompt or "",
        )

    def _get_temperature(self, category: QuestionCategory | None) -> float:
        """
        根据问题分类获取生成温度。

        两类默认都是 0.3：业务问答以事实为主，低温避免小模型改写规则；
        两个参数分开保留，便于按场景单独调高或调低。

        Args:
            category: 问题分类

        Returns:
            生成温度值
        """
        if category == QuestionCategory.OPERATION_GUIDE:
            return self.standard_temperature
        return self.flexible_temperature

    async def _retrieve(
        self,
        question: Question,
        history: list[Message] | None,
        category: QuestionCategory | None,
    ) -> RAGResult:
        """
        执行 RAG 检索。

        有对话历史时先把追问改写成可独立检索的问题，再拿去检索。
        改写失败会退回原问题，不影响主链路。

        Args:
            question: 问题对象
            history: 对话历史
            category: 问题分类

        Returns:
            RAG 检索结果

        Raises:
            KnowledgeNotFoundError: 未找到相关知识
        """
        search_query = await self.query_rewriter.rewrite(question.text, history)

        # 有截图描述时并入检索词：用户原文常常是「这个报错怎么办」这类
        # 无检索价值的话，截图内容（报错文案、字段名）才是关键线索。
        if getattr(question, "image_context", "").strip():
            merged = f"{question.text} {question.image_context}".strip()
            search_query = merged[:800]
            logger.info(
                "合并截图内容到检索词 | text={} | image_ctx={}",
                question.text[:50], question.image_context[:120],
            )

        rag_result = await self.rag_pipeline.query(
            question=question,
            history=history,
            category=category,
            search_query=search_query,
        )

        if not rag_result.documents:
            # 有截图时允许空知识继续：用户可能只是问「图里报的什么问题」，
            # 不依赖知识库，按截图内容作答即可。
            if getattr(question, "image_context", "").strip():
                logger.info(
                    "RAG 未命中但有截图内容，按截图作答 | question={}",
                    question.text[:50],
                )
                return rag_result
            logger.warning(
                "RAG 检索未命中 | question={} | has_image=False",
                question.text[:50],
            )
            raise KnowledgeNotFoundError(
                f"未找到与问题相关的知识: {question.text[:50]}"
            )

        logger.info(
            "检索结果 | top_k={} | sources={}",
            len(rag_result.documents),
            rag_result.sources,
        )

        return rag_result

    async def _generate(
        self,
        prompt: str,
        category: QuestionCategory | None,
        temperature: float,
        on_chunk: "Any | None" = None,
    ) -> str:
        """
        调用 LLM 生成答案。

        Args:
            prompt: 组装好的 Prompt
            category: 问题分类
            temperature: 生成温度
            on_chunk: 流式回调（可选）。传入后走 generate_stream，
                每个「可见文本」增量回调一次。

        Returns:
            LLM 生成的原始文本

        Raises:
            LLMServiceError: LLM 服务调用失败
        """
        options = GenerateOptions(
            temperature=temperature,
            max_tokens=settings.LLM_MAX_TOKENS,
        )

        # 有供应商管理器时取当前 provider 的客户端，支持运行时切换；
        # 否则用注入的固定客户端（便于测试与独立使用）。
        llm = self.provider_manager.llm if self.provider_manager is not None else self.llm

        if on_chunk is not None:
            streamed = await self._generate_streaming(llm, prompt, options, on_chunk)
            if streamed is not None:
                logger.debug(
                    "LLM 流式生成完成 | provider={} | text_len={}",
                    self.provider_manager.current if self.provider_manager is not None else "fixed",
                    len(streamed),
                )
                return streamed
            # 流式不可用（客户端无 generate_stream 或首包前失败）→ 回退非流式

        answer_text = await llm.generate(prompt, options)

        logger.debug(
            "LLM 生成完成 | provider={} | text_len={} | temperature={}",
            self.provider_manager.current if self.provider_manager is not None else "fixed",
            len(answer_text),
            temperature,
        )

        return answer_text

    async def _generate_streaming(
        self,
        llm: Any,
        prompt: str,
        options: GenerateOptions,
        on_chunk: Any,
    ) -> str | None:
        """
        流式生成并把可见增量回调给调用方。

        思考模型的 <think>...</think> 过程不能展示给用户：这里对累计文本做
        可见化处理（去掉已完成/未闭合的 think 块），只回调「新增的可见部分」。

        Args:
            llm: 当前 LLM 客户端
            prompt: Prompt
            options: 生成选项
            on_chunk: 增量回调（async）

        Returns:
            完整原始文本；流式不可用或首包前失败时返回 None（调用方回退）。
        """
        if not hasattr(llm, "generate_stream"):
            return None

        raw = ""
        emitted = ""
        try:
            async for piece in llm.generate_stream(prompt, options):
                if not piece:
                    continue
                raw += piece
                visible = _visible_text(raw)
                if visible.startswith(emitted):
                    delta = visible[len(emitted):]
                    if delta:
                        emitted = visible
                        await _safe_emit(on_chunk, emitted)
                else:
                    # 可见文本回退（罕见，如标签重排）→ 全量重发
                    emitted = visible
                    await _safe_emit(on_chunk, emitted)
            return raw
        except Exception as e:
            if raw:
                logger.warning(
                    "流式生成中途失败，保留已生成部分 | len={} | error={}",
                    len(raw), str(e),
                )
                return raw
            logger.warning("流式生成失败，回退非流式 | error={}", str(e))
            return None

    def _is_refusal(self, text: str) -> bool:
        """是否「没有资料」式拒答（实现见 src.services.decision.is_refusal）。"""
        return is_refusal(text)

    def _post_process(self, answer_text: str, rag_result: RAGResult) -> str:
        """
        对 LLM 生成的答案进行后处理。

        处理流程:
        1. 检查空回复
        2. 去除 <think> 标签内容
        3. 统一编号格式（针对操作指南类）

        Args:
            answer_text: LLM 生成的原始文本
            rag_result: RAG 检索结果

        Returns:
            处理后的答案文本
        """
        if not answer_text or not answer_text.strip():
            return "抱歉，暂时无法生成回答，请稍后再试。"

        result = answer_text.strip()

        # 去除 <think>...</think> 标签（部分模型会输出思考过程）
        result = strip_think_tags(result)

        # 操作指南类：确保步骤编号格式一致（1. 2. 3.）
        if rag_result.category == QuestionCategory.OPERATION_GUIDE:
            # 统一 "步骤1：" 或 "Step 1:" 为 "1. "
            result = re.sub(
                r"^(步骤\s*(\d+)\s*[：:]\s*)",
                r"\2. ",
                result,
                flags=re.MULTILINE,
            )

        return result

    def _check_grounding(
        self, answer_text: str, rag_result: RAGResult
    ) -> tuple[list[str], list[str]]:
        """
        接地校验：答案里的具体项能否在资料里找到出处。

        只对「依据知识库作答」的情况生效：有截图且检索为空时，答案来自截图，
        不能拿知识库上下文去要求它，故跳过。

        在主卡回链基础上，额外区分「仅出现在补充卡、不在主要依据卡」的具体项
        （cross_card）：这类是跨卡拼凑信号，不删答案，只写 trace 统计。

        Args:
            answer_text: 后处理后的答案文本
            rag_result: 检索结果（含组装好的 Prompt、主卡文档与知识上下文）

        Returns:
            (不可回链的具体项原文列表, 仅出现在非主卡的具体项原文列表)；
            均为空表示通过或未启用
        """
        if not settings.RAG_GROUNDING_ENABLED:
            return [], []
        # 无截图依据时，资料就是 Prompt 里的知识库部分；有截图且无知识时不校验
        if not rag_result.documents:
            return [], []
        # 只回链知识库上下文，不用整段 Prompt：系统提示词自带
        # 「订单管理 → 新建订单」这类示例，拿整段 Prompt 校验会让模型编造的
        # 路径命中示例、硬校验形同虚设。缺省（旧构造/测试）退回整段 Prompt。
        context = rag_result.knowledge_context or rag_result.prompt or ""
        if not context:
            return [], []
        try:
            primary_doc = rag_result.documents[0]
            # 主卡回链文本：title+content+命中的 detail 块；测试替身/旧构造
            # 可能不是字符串，非字符串一律忽略，主卡为空时不做跨卡区分。
            primary_parts: list[str] = []
            for val in (getattr(primary_doc, "title", ""), getattr(primary_doc, "content", "")):
                if isinstance(val, str) and val:
                    primary_parts.append(val)
            hits = getattr(primary_doc, "detail_hits", None)
            if isinstance(hits, (list, tuple)):
                primary_parts.extend(str(h) for h in hits if isinstance(h, str) and h)
            primary = "\n".join(primary_parts)
            result = verify_grounding_primary(answer_text, primary, context)
        except Exception as e:
            # 校验是增强能力，失败不应影响主链路
            logger.warning("接地校验失败，跳过 | error={}", str(e))
            return [], []
        cross = result.cross_card_texts if primary else []
        if cross:
            logger.info(
                "接地校验：具体项仅在补充卡出现 | cross_card={} | question_id={}",
                cross[:5], rag_result.question.id,
            )
        if result.passed:
            return [], cross
        inc("sdt_grounding_flagged_total")
        logger.info(
            "接地校验命中 | unsupported={} | question_id={}",
            result.unsupported_texts[:5], rag_result.question.id,
        )
        return result.unsupported_texts, cross

    @staticmethod
    def _append_grounding_note(answer_text: str, unsupported: list[str]) -> str:
        """
        在答案末尾追加「资料中未提到」的显式标注。

        不删除已生成的答案，只把无法溯源的项单列出来，避免编造值被当成事实。

        Args:
            answer_text: 原答案
            unsupported: 不可回链的具体项

        Returns:
            追加标注后的答案
        """
        items = "、".join(f"「{x}」" for x in unsupported[:6])
        return (
            f"{answer_text}\n\n> ⚠️ 以下内容资料中未提到，请以系统实际配置为准：{items}"
        )

    def _is_low_relevance(self, rag_result: RAGResult) -> bool:
        """检索是否未真正命中相关卡（实现见 src.services.decision.is_low_relevance）。"""
        return is_low_relevance(rag_result, self._dense_confirm_threshold())

    def _dense_confirm_threshold(self) -> float:
        """
        语义确认阈值，按当前 **embedding** provider 取值。

        委托 `src.rag.thresholds` 单点实现，避免与 HybridRetriever 重复。

        Returns:
            余弦相似度阈值
        """
        return dense_confirm_threshold(self.provider_manager)

    def _calculate_confidence(
        self,
        rag_result: RAGResult,
        category: QuestionCategory | None,
    ) -> float:
        """回答置信度（实现见 src.services.decision.calculate_confidence）。"""
        return calculate_confidence(
            rag_result, category, self._dense_confirm_threshold()
        )

    def _attach_similar_titles(
        self,
        answer: Answer,
        rag_result: RAGResult,
        limit: int = 3,
    ) -> Answer:
        """
        未命中时在回复里追加「你是不是想问…」的相近卡标题。

        没有候选时不加（避免空指引）；有候选但未确认相关时，候选的
        title 本身就是用户问法，列出可让用户换个说法自助命中。

        只给标题时，干扰项（「只差一点」的相邻卡，如问打印机却列出
        「打印设置」）会让人以为机器人听懂了。因此每条补上所属模块与
        一句话结论：用户能自己判断「这不是我要的」，比一个光秃秃的
        标题更难被误导（问题清单 #21）。

        Args:
            answer: 原始回答
            rag_result: 检索结果
            limit: 最多列出的标题数

        Returns:
            可能追加了相近标题的 Answer
        """
        entries: list[str] = []
        seen: set[str] = set()
        for doc in rag_result.documents:
            title = str(getattr(doc, "title", "") or "").strip()
            if not title or title in seen:
                continue
            seen.add(title)
            parts = [title]
            module = str(getattr(doc, "module", "") or "").strip()
            if module:
                parts.append(f"（{module}）")
            one_liner = str(getattr(doc, "one_liner", "") or "").strip()
            if one_liner and one_liner != title:
                parts.append(f"：{one_liner[:40]}")
            entries.append("- " + "".join(parts))
            if len(entries) >= limit:
                break
        if not entries:
            return answer

        hint = "\n\n这些是你想问的吗（如果不是，换个说法或补充页面/报错原文）：\n"
        hint += "\n".join(entries)
        return answer.model_copy(update={"text": answer.text + hint})

    def _create_no_match_answer(
        self,
        question: Question,
        category: QuestionCategory | None,
    ) -> Answer:
        """
        创建未匹配知识的回复。

        Args:
            question: 问题对象
            category: 问题分类

        Returns:
            状态为 NO_MATCH 的 Answer
        """
        text = (
            "抱歉，当前知识库中未找到与您问题相关的内容。\n\n"
            "您可以尝试:\n"
            "- 使用更具体的关键词描述问题\n"
            "- 提供页面名称或功能模块信息\n"
            "- 联系管理员补充相关知识"
        )
        return Answer(
            id=str(uuid4()),
            question_id=question.id,
            text=text,
            sources=[],
            confidence=0.0,
            category=category or QuestionCategory.GENERAL,
            status=AnswerStatus.NO_MATCH,
            # 检索完全没命中 → 真知识空缺
            no_match_reason="gap",
        )

    def _create_error_answer(
        self,
        question: Question,
        message: str,
    ) -> Answer:
        """
        创建错误状态回复。

        Args:
            question: 问题对象
            message: 错误提示消息

        Returns:
            状态为 ERROR 的 Answer
        """
        return Answer(
            id=str(uuid4()),
            question_id=question.id,
            text=message,
            sources=[],
            confidence=0.0,
            category=QuestionCategory.GENERAL,
            status=AnswerStatus.ERROR,
        )

    async def _save_record(self, question: Question, answer: Answer) -> None:
        """
        保存问答记录到数据库（放线程池，不阻塞事件循环）。

        SQLite 连接是同步的，WAL + busy_timeout=5s 意味着并发写时最坏可在
        事件循环里阻塞 5 秒——期间所有 worker 的问答、卡片流式刷新都会被
        挂住。这里整体丢到线程池执行，落库延迟不再影响回答链。

        失败时仅记录日志，不影响主流程返回。

        Args:
            question: 问题对象
            answer: 回答对象
        """
        await asyncio.to_thread(self._save_record_sync, question, answer)

    def _save_record_sync(self, question: Question, answer: Answer) -> None:
        """
        问答记录落库的实际实现（同步，由 _save_record 在线程池中调用）。

        Args:
            question: 问题对象
            answer: 回答对象
        """
        try:
            self.question_repo.save(question, answer)
            logger.debug(
                "问答记录已保存 | question_id={} | answer_id={}",
                question.id,
                answer.id,
            )
        except Exception as e:
            logger.error(
                "保存问答记录失败 | question_id={} | error={}",
                question.id,
                str(e),
            )

        # 审核库（MySQL）：多服务写、后端审核页读的共享数据。
        # 失败进本地补推队列，不阻断问答；未启用则跳过。
        try:
            from src.infrastructure.qa_audit_store import get_record_store
            from src.infrastructure.repositories.question_repo import _is_synthetic_sender

            store = get_record_store()
            if store.enabled:
                trace = answer.retrieval_trace or {}
                store.save_question({
                    "record_id": answer.id,
                    "question": question.text,
                    "answer": answer.text,
                    "status": answer.status.value,
                    "category": answer.category.value if answer.category else None,
                    "confidence": answer.confidence,
                    "sources": json.dumps(answer.sources, ensure_ascii=False),
                    "prompt_cards": json.dumps(
                        trace.get("prompt_cards") or [], ensure_ascii=False
                    ),
                    "prompt_text": answer.prompt_text or "",
                    "no_match_reason": answer.no_match_reason or None,
                    "retrieval_trace": (
                        json.dumps(answer.retrieval_trace, ensure_ascii=False)
                        if answer.retrieval_trace else None
                    ),
                    "user_id": question.sender_id,
                    "conversation_id": question.conversation_id,
                    "is_synthetic": _is_synthetic_sender(question.sender_id),
                    "created_at": answer.created_at.strftime("%Y-%m-%d %H:%M:%S"),
                })
        except Exception as e:
            logger.warning("审核库写入异常（不影响问答） | error={}", str(e))


# ============================================================================
# 服务层异常
# ============================================================================

class QAServiceError(Exception):
    """问答服务异常"""
    pass

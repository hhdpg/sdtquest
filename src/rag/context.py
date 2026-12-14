"""上下文组装模块

将检索结果组装为 LLM Prompt。
"""

from loguru import logger

from src.config import settings
from src.domain.enums import QuestionCategory
from src.domain.models import KnowledgeItem, Message
from src.llm.prompts.qa import build_qa_prompt
from src.rag.trace import RetrievalTrace


class ContextAssembler:
    """
    上下文组装器

    将检索到的知识文档、对话历史和用户问题组装为最终 Prompt。

    Attributes:
        max_turns: 最大对话历史轮数
        provider_manager: LLM 供应商管理器。传入后按当前 provider
            选择上下文长度预算（GLM 窗口大，可容纳更长的卡片）
    """

    def __init__(self, max_turns: int | None = None, provider_manager=None):
        """
        初始化上下文组装器

        Args:
            max_turns: 最大对话历史轮数，默认取 SESSION_CONTEXT_TURNS。
                轮数口径与 SessionManager 一致（一问一答算一轮）
            provider_manager: LLM 供应商管理器（可选）
        """
        self.max_turns = (
            max_turns if max_turns is not None else settings.SESSION_CONTEXT_TURNS
        )
        self.provider_manager = provider_manager
        logger.info("ContextAssembler 初始化 | max_turns={}", self.max_turns)

    def assemble(
        self,
        question: str,
        docs: list[KnowledgeItem],
        history: list[Message] | None = None,
        category: QuestionCategory | None = None,
        image_context: str = "",
        trace: "RetrievalTrace | None" = None,
        knowledge_out: dict | None = None,
    ) -> str:
        """
        组装完整的 Prompt

        Args:
            question: 用户问题
            docs: 检索到的知识文档
            history: 对话历史
            category: 问题分类
            image_context: 截图识别出的文字描述（无截图时为空）
            trace: 分阶段记录对象（可选）。传入后按真实的截断动作写
                `prompt_truncated`（单卡超长/总预算超出），供诊断面板使用；
                不再用「Prompt 总长度猜阈值」的口径。
            knowledge_out: 回传知识库上下文原文（可选，写入 "text"）。
                接地校验只回链知识库部分，不能拿含示例的整段 Prompt 校验。

        Returns:
            完整的 Prompt 字符串
        """
        # 构建知识上下文
        knowledge_context = self._build_knowledge_context(docs, trace=trace)
        if knowledge_out is not None:
            knowledge_out["text"] = knowledge_context

        # 构建对话历史
        conversation_history = self._build_conversation_history(history)

        # 确定是否为标准操作类
        is_standard = self._is_standard_category(category)

        # 有截图描述时并入问题，让文本模型结合截图内容作答
        effective_question = question
        if image_context.strip():
            effective_question = (
                f"{question}\n\n【用户随消息发送的截图内容（供参考）】\n{image_context.strip()}"
            )

        # 使用 Prompt 模板构建
        prompt = build_qa_prompt(
            question=effective_question,
            knowledge_context=knowledge_context,
            conversation_history=conversation_history,
            is_standard=is_standard,
            has_image=bool(image_context.strip()),
        )

        logger.debug(
            "Prompt 组装完成 | question_len={} | docs={} | history={} | prompt_len={}",
            len(question), len(docs),
            len(history) if history else 0,
            len(prompt)
        )

        return prompt

    def _build_knowledge_context(
        self,
        docs: list[KnowledgeItem],
        trace: RetrievalTrace | None = None,
    ) -> str:
        """
        构建知识上下文文本

        会按单文档和整体上限截断，避免 prompt 超出模型上下文窗口
        导致回答被截断（9B 模型在超长 prompt 下只输出前几个 token）。
        GLM 窗口远大于本地模型，使用更宽松的上限。

        截断事实写回 trace.prompt_truncated（单卡超长或被总预算跳过都算），
        不再由调用方按「Prompt 总长度 ≥ 某个写死的数字」推断——那种口径
        在 GLM（12000 预算）下会把未截断的 Prompt 误标为已截断。

        Args:
            docs: 知识文档列表
            trace: 分阶段记录对象（可选）

        Returns:
            格式化的知识上下文字符串
        """
        if not docs:
            return "（无相关知识）"

        glm = (
            self.provider_manager is not None
            and self.provider_manager.current == "glm"
        )
        max_doc_chars = (
            settings.RAG_MAX_DOC_CHARS_GLM if glm else settings.RAG_MAX_DOC_CHARS
        )
        max_total_chars = (
            settings.RAG_MAX_CONTEXT_CHARS_GLM if glm
            else settings.RAG_MAX_CONTEXT_CHARS
        )

        parts = []
        used = 0
        for i, doc in enumerate(docs, 1):
            raw = doc.content
            content = self._strip_document_header(raw)

            # 详情层：body 是摘要层，detail 是长内容。检索阶段已按块命中，
            # 这里只回填「命中的 detail 块」，而不是整篇 detail——长知识
            # 整篇塞进 Prompt 会挤掉其它卡、也会让模型抓不到重点。
            # 兜底：没有块命中（如 sparse-only 命中）且卡带 detail 时，
            # 追加 detail 开头一段，保证细节问题仍有内容可答。
            detail_parts = list(getattr(doc, "detail_hits", []) or [])
            if not detail_parts:
                full_detail = getattr(doc, "detail", "") or ""
                if full_detail:
                    detail_parts = [full_detail[:1000]]
            for part in detail_parts:
                if part and part not in content:
                    content = f"{content}\n\n【详情】\n{part}"

            if len(content) > max_doc_chars:
                content = content[:max_doc_chars] + "\n...(内容过长已截断)"
                if trace is not None:
                    trace.prompt_truncated = True
                logger.debug(
                    "知识文档超长已截断 | title={} | 原始长度={}",
                    doc.title, len(raw),
                )

            # 主/辅分层：首卡是主要依据，其余为补充/关联。
            # 小模型在 5~8 张并列卡里容易泛泛总结，明确主次能显著收敛答案。
            role = self._doc_role(doc, i)
            doc_parts = [f"【{role}】{doc.title}"]

            # 添加页面信息（只给菜单名，不给代码路由：
            # 前端路由如 /adiBus/order 业务人员看不懂，且会被模型照抄进答案）
            if doc.page_name:
                doc_parts.append(f"所属模块: {doc.page_name}")

            # 菜单入口：知识卡片的 page_path 是中文菜单层级
            #（如「订单管理 → 订单列表」），是用户唯一能照做的定位信息，
            # 必须保留。但代码解析来的知识 page_path 是 URL / 前端路由，
            # 业务人员看不懂，过滤掉。
            entry_path = self._usable_entry_path(doc.page_path)
            if entry_path:
                doc_parts.append(f"入口: {entry_path}")

            # 添加内容
            doc_parts.append(f"内容: {content}")

            # 前置条件：很多「为什么没有这个字段/按钮」的答案就在这里，
            # 以前 schema 有、Prompt 不读，等于设计好的答案载体空转。
            pre = [str(p).strip() for p in (getattr(doc, "preconditions", []) or [])
                   if str(p).strip()]
            if pre:
                doc_parts.append("前置条件: " + "；".join(pre))

            # 字段含义：字段名 → 含义（字段类问题的直接答案）。
            fields = getattr(doc, "fields", None) or {}
            if isinstance(fields, dict) and fields:
                pairs = [
                    f"{k}={v}" for k, v in fields.items() if str(k).strip() and str(v).strip()
                ]
                if pairs:
                    doc_parts.append("字段说明: " + "；".join(pairs[:20]))

            # 适用范围：applies 正向说明；not_applies 明确「此卡不适用」，
            # 帮模型避免把卡内容硬套到不匹配的场景。
            scope = getattr(doc, "scope", None) or {}
            if isinstance(scope, dict):
                applies = [str(x).strip() for x in (scope.get("applies") or []) if str(x).strip()]
                not_applies = [
                    str(x).strip() for x in (scope.get("not_applies") or []) if str(x).strip()
                ]
                if applies:
                    doc_parts.append("适用于: " + "、".join(applies))
                if not_applies:
                    doc_parts.append("不适用于: " + "、".join(not_applies))

            # 添加标签
            if doc.tags:
                doc_parts.append(f"标签: {', '.join(doc.tags)}")

            block = "\n".join(doc_parts)

            # 整体预算控制：超限则停止追加后续文档
            if used + len(block) > max_total_chars:
                if trace is not None:
                    trace.prompt_truncated = True
                logger.info(
                    "上下文达到长度上限，其余文档已跳过 | 已用={} | 上限={} | 跳过数量={}",
                    used, max_total_chars, len(docs) - (i - 1),
                )
                break

            parts.append(block)
            used += len(block)

        return "\n\n".join(parts)

    @staticmethod
    def _doc_role(doc: KnowledgeItem, index: int) -> str:
        """
        标注文档在上下文中的角色，供模型区分主次。

        Args:
            doc: 知识文档
            index: 从 1 开始的序号

        Returns:
            「主要依据」/「补充资料」/「关联信息」
        """
        source = getattr(doc, "relevance_source", "")
        if index == 1:
            return "主要依据"
        if source == "related":
            return "关联信息"
        return "补充资料"

    @staticmethod
    def _usable_entry_path(page_path: str | None) -> str:
        """
        判断 page_path 能否给业务人员看。

        知识卡片填的是中文菜单层级（如「订单管理 → 新建订单」），可以直接展示；
        代码解析来的知识填的是 URL 或前端路由（如 https://… /adiBus/order），
        业务人员看不懂，也不该出现在答案里。

        Args:
            page_path: 知识条目的 page_path

        Returns:
            可展示的菜单路径；不可用时返回空字符串
        """
        if not page_path:
            return ""

        value = page_path.strip()
        if not value or value.startswith(("/", "http://", "https://")):
            return ""

        return value

    @staticmethod
    def _strip_document_header(content: str) -> str:
        """
        去掉向量库文档里自带的标题/页面/路径/标签行。

        向量库存的 document 是 to_document_string() 的产物，已包含
        「标题: …\n页面: …\n路径: …\n内容: …\n标签: …」。
        组装 Prompt 时又拼了一遍标题和标签，会白占约 150 字/卡。

        Args:
            content: 向量库中的原始文档字符串

        Returns:
            只保留正文（若不符合该格式则原样返回）
        """
        marker = "\n内容: "
        idx = content.find(marker)
        if not content.startswith("标题: ") or idx < 0:
            return content

        body = content[idx + len(marker):]

        # 去掉末尾的「标签: …」行
        tag_marker = "\n标签: "
        tag_idx = body.rfind(tag_marker)
        if tag_idx >= 0:
            body = body[:tag_idx]

        return body.strip()

    def _build_conversation_history(
        self,
        history: list[Message] | None,
    ) -> str:
        """
        构建对话历史文本

        Args:
            history: 对话历史

        Returns:
            格式化的对话历史字符串
        """
        if not history:
            return "（无历史记录）"

        # 取最近的几轮对话（一轮 = 用户 + 助手两条）
        recent = history[-self.max_turns * 2:]

        parts = []
        for msg in recent:
            role = "用户" if msg.is_user() else "助手"
            parts.append(f"{role}: {msg.content}")

        return "\n".join(parts) if parts else "（无历史记录）"

    def _is_standard_category(self, category: QuestionCategory | None) -> bool:
        """
        判断是否为标准操作类

        Args:
            category: 问题分类

        Returns:
            True 表示标准操作类，False 表示灵活推理类
        """
        if category is None:
            return False
        return category == QuestionCategory.OPERATION_GUIDE

    def format_sources(self, docs: list[KnowledgeItem]) -> list[str]:
        """
        格式化引用来源

        Args:
            docs: 知识文档列表

        Returns:
            引用来源列表
        """
        sources = []
        for doc in docs:
            if doc.page_name:
                sources.append(f"{doc.page_name} - {doc.title}")
            else:
                sources.append(doc.title)
        return sources

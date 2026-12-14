"""RAG 主流程模块

编排完整的检索增强生成流程。
"""

from dataclasses import dataclass
from typing import Any

from loguru import logger

from src.domain.enums import QuestionCategory
from src.domain.models import KnowledgeItem, Message, Question
from src.rag.context import ContextAssembler
from src.rag.retriever import HybridRetriever
from src.rag.trace import RetrievalTrace


@dataclass
class RAGResult:
    """
    RAG 检索结果

    Attributes:
        question: 原始问题
        prompt: 组装好的 Prompt
        documents: 检索到的知识文档
        sources: 引用来源列表
        category: 问题分类
        search_query: 实际用于检索的查询（追问改写后与 question.text 不同）
    """
    question: Question
    prompt: str
    documents: list[KnowledgeItem]
    sources: list[str]
    category: QuestionCategory | None = None
    search_query: str = ""
    # 知识库上下文（不含系统提示词与问题）。接地校验只拿这部分做回链：
    # 系统提示词里可能带格式示例，若拿整段 Prompt 校验，模型编造的内容
    # 可能命中示例、让硬校验失效。
    knowledge_context: str = ""
    # 分阶段检索记录（dense/sparse/rrf/rerank/prompt），供诊断与落库
    trace: "RetrievalTrace | None" = None


class RAGPipeline:
    """
    RAG 主流程编排

    编排完整的检索流程：
    1. 根据问题类型选择检索策略
    2. 执行混合检索
    3. 组装上下文
    4. 返回 RAGResult

    Attributes:
        retriever: 检索器
        context_assembler: 上下文组装器
    """

    def __init__(
        self,
        retriever: HybridRetriever | None = None,
        context_assembler: ContextAssembler | None = None,
    ):
        """
        初始化 RAG 管道

        Args:
            retriever: 检索器实例，缺省使用 HybridRetriever
            context_assembler: 上下文组装器实例
        """
        self.retriever = retriever or HybridRetriever()
        self.context_assembler = context_assembler or ContextAssembler()
        logger.info(
            "RAGPipeline 初始化 | retriever_type={}",
            type(self.retriever).__name__
        )

    async def query(
        self,
        question: Question,
        history: list[Message] | None = None,
        category: QuestionCategory | None = None,
        filters: dict[str, Any] | None = None,
        search_query: str | None = None,
    ) -> RAGResult:
        """
        执行 RAG 检索流程

        Args:
            question: 用户问题
            history: 对话历史
            category: 问题分类
            filters: 检索过滤条件
            search_query: 实际用于检索的查询文本。追问经改写后由上层传入；
                为 None 时使用 question.text

        Returns:
            RAGResult 对象
        """
        logger.info(
            "开始 RAG 流程 | question_id={} | category={}",
            question.id, category.value if category else None
        )

        try:
            # 分阶段 trace：定位「正确的卡在哪一步被丢」，不影响检索结果
            trace = RetrievalTrace(
                query=question.text,
                search_query=search_query or question.text,
                category=category.value if category else "",
            )

            # 执行检索
            documents = await self.retriever.retrieve(
                query=search_query or question.text,
                top_k=None,  # 使用默认值
                threshold=None,
                category=category,
                filters=filters,
                trace=trace,
            )

            # related 一跳扩展：主卡确认相关时，补最多 2 张关联卡，
            # 解决「跨卡问题只答一半」。仅 HybridRetriever 支持。
            if hasattr(self.retriever, "expand_related"):
                documents = self.retriever.expand_related(documents, limit=2)

            # 组装上下文
            knowledge_ctx: dict = {}
            prompt = self.context_assembler.assemble(
                question=question.text,
                docs=documents,
                history=history,
                category=category,
                image_context=getattr(question, "image_context", ""),
                trace=trace,
                knowledge_out=knowledge_ctx,
            )

            # 构建引用来源
            sources = self.context_assembler.format_sources(documents)

            trace.prompt_cards = [d.id for d in documents]
            # prompt_truncated 由 ContextAssembler 按真实截断动作写入
            # （单卡超长 / 总预算跳过后续卡）；不再按 Prompt 总长度猜阈值，
            # 否则 GLM（12000 预算）下未截断的 Prompt 会被误标为已截断。

            result = RAGResult(
                question=question,
                prompt=prompt,
                documents=documents,
                sources=sources,
                category=category,
                search_query=search_query or question.text,
                knowledge_context=knowledge_ctx.get("text", ""),
                trace=trace,
            )

            logger.info(
                "RAG 流程完成 | docs_found={} | prompt_len={} | rewritten={}",
                len(documents), len(prompt),
                bool(search_query and search_query != question.text),
            )

            return result

        except Exception as e:
            logger.error("RAG 流程失败 | error={}", str(e))
            raise

    async def query_simple(
        self,
        question_text: str,
        top_k: int = 5,
    ) -> list[KnowledgeItem]:
        """
        简单查询接口（仅检索，不组装 Prompt）

        Args:
            question_text: 问题文本
            top_k: 返回数量

        Returns:
            知识条目列表
        """
        return await self.retriever.retrieve(
            query=question_text,
            top_k=top_k,
        )

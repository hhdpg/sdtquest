"""回答模型"""

from datetime import datetime
from uuid import uuid4

from pydantic import BaseModel, Field

from src.domain.enums import AnswerStatus, QuestionCategory


class Answer(BaseModel):
    """
    生成的回答模型

    Attributes:
        id: 回答唯一标识 (UUID)
        question_id: 关联的问题 ID
        text: 回答文本内容
        sources: 引用的知识文档 ID 列表
        confidence: 回答置信度 (0.0-1.0)
        category: 问题分类
        status: 回答状态
        created_at: 回答创建时间
    """
    id: str = Field(default_factory=lambda: str(uuid4()))
    question_id: str = Field(..., min_length=1)
    text: str = Field(default="")
    sources: list[str] = Field(default_factory=list)
    # 原始资料链接（1-2 条），由 source_links 按卡片 source_ref 匹配映射表得到。
    # 与 sources（命中卡标题）不同：这是给用户点的文档入口。
    reference_links: list[dict[str, str]] = Field(default_factory=list)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    category: QuestionCategory = Field(default=QuestionCategory.GENERAL)
    status: AnswerStatus = Field(default=AnswerStatus.SUCCESS)
    # 未命中分型：refusal=检索命中却被判没资料；gap=检索无结果。
    # 仅 status=NO_MATCH 时有意义，供自我进化洞察区分「误伤」与「真缺知识」。
    no_match_reason: str = ""
    # 分阶段检索记录（dense/sparse/rrf/rerank/prompt）。诊断用，
    # 记录卡在哪一步被丢；不含正文，体积可控。
    retrieval_trace: dict = Field(default_factory=dict)
    # 实际发给 LLM 的完整 Prompt 正文（排查「模型到底读到了什么」）。
    # 单独成字段而不是塞进 retrieval_trace：trace 只留 card_id/分数，
    # 全文只存一份（落库为独立列），避免同一条记录里存两遍。
    prompt_text: str = ""
    created_at: datetime = Field(default_factory=datetime.now)

    def is_successful(self) -> bool:
        """判断回答是否成功"""
        return self.status == AnswerStatus.SUCCESS

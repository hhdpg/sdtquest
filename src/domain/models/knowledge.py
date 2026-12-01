"""知识条目模型"""

from datetime import datetime
from uuid import uuid4

from pydantic import BaseModel, Field

from src.domain.enums import KnowledgeType


class KnowledgeItem(BaseModel):
    """
    知识条目模型

    表示一条从代码解析或手动文档中提取的知识

    Attributes:
        id: 知识条目唯一标识 (UUID)
        type: 知识类型
        title: 知识标题
        content: 知识内容（详细描述）
        page_name: 所属页面名称（可选）
        page_path: 页面路由路径（可选）
        source_file: 来源文件路径（可选）
        tags: 标签列表，用于过滤检索
        embedding: 向量表示（入库后由向量库管理）
        created_at: 创建时间
        updated_at: 更新时间
    """
    id: str = Field(default_factory=lambda: str(uuid4()))
    type: KnowledgeType = Field(default=KnowledgeType.MANUAL)
    title: str = Field(..., min_length=1, max_length=500)
    content: str = Field(..., min_length=1)
    page_name: str | None = None
    page_path: str | None = None
    source_file: str | None = None
    tags: list[str] = Field(default_factory=list)
    # 卡片 schema 专有字段：一句话答案与业务模块。
    # 检索重排需要原始 one_liner（不能用 content 首句还原，句号会被吞掉）。
    one_liner: str | None = None
    module: str | None = None
    # 规则重排给出的相关性分（供上层判断「检索是否真的命中相关卡」）。
    # 0 表示未经过规则重排或规则未给出有效分。
    relevance: float = 0.0
    # 由哪一路召回确认相关：dense=语义相似度过线，rule=规则重排过线。
    # 规则只看 title/one_liner/anchors 的字面重合，用户口语换说法时
    # 会出现「语义召回对了、规则判 0」的误杀，因此两者不能混为一谈。
    relevance_source: str = ""
    # Dense 检索的余弦相似度（0~1）。规则分未确认时用它兜底判断相关度。
    dense_similarity: float = 0.0
    # 关联卡 id 列表（卡片 schema 的 related）。过去填了 239/239 却不读，
    # 跨卡问题（「审批通过后多久发出」需要流程卡+规则卡）只能靠碰巧同进 top_k。
    related: list[str] = Field(default_factory=list)
    # 详情层：正文超 600 字时，把细节拆到这里，命中后回填进 Prompt。
    # 为空表示没有额外详情（只用 content/body）。
    detail: str = ""
    embedding: list[float] | None = None
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)

    def to_document_string(self) -> str:
        """转换为用于向量化的文档字符串"""
        parts = [f"标题: {self.title}"]

        if self.page_name:
            parts.append(f"页面: {self.page_name}")
        if self.page_path:
            parts.append(f"路径: {self.page_path}")

        parts.append(f"内容: {self.content}")

        if self.tags:
            parts.append(f"标签: {', '.join(self.tags)}")

        return "\n".join(parts)

    def get_metadata(self) -> dict:
        """获取用于向量库存储的元数据"""
        return {
            "type": self.type.value,
            "title": self.title,
            "page_name": self.page_name or "",
            "page_path": self.page_path or "",
            "source_file": self.source_file or "",
            "tags": ",".join(self.tags),
        }

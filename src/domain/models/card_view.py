"""卡片检索视图模型。

一张知识卡在检索阶段被拆成多个「视图」分别向量化：
    · qa      问法视图：用户会怎么问（title + anchors + question_patterns）
    · summary 结论视图：一句话答案（title + one_liner）
    · detail  正文块视图：细节内容按块切分（detail，为空时回退 body）

为什么需要视图：
    一张卡同时承载「用户问法」和「答案内容」两个不同语义空间。单向量
    会把 body 的长文本稀释进标题语义里，细节类问题（「审批超时多久」
    「这个字段啥意思」）召回不到。拆成视图后每个向量的语义更单一。

向量 id 与卡片 id 的关系：
    向量 id 形如 ``{card_id}#{view}[#c{chunk_index}]``，但卡片自身的 id
    始终是 ``card_id``。视图 id 只存在于向量库层，检索后必须按 card_id
    聚合回卡片，否则一张长卡的多块会占满候选池把其它卡挤掉。
"""

from dataclasses import dataclass, field


@dataclass
class CardView:
    """
    卡片的一个检索视图（对应向量库中的一条记录）。

    Attributes:
        vector_id: 向量库主键，形如 ``{card_id}#{view}#cN``
        card_id: 归属卡片 id（聚合与磁盘回填的唯一键）
        view: 视图类型，qa / summary / detail
        chunk_index: 正文块序号（qa/summary 为 -1）
        chunk_title: 该块的标题路径（如「审批规则 › 超时与驳回」）
        text: 用于向量化的文本（已含 ``[模块/类型/标题]`` 前缀，块可独立读懂）
        metadata: 写入向量库的元数据（标量字段）
    """

    vector_id: str
    card_id: str
    view: str
    text: str
    chunk_index: int = -1
    chunk_title: str = ""
    metadata: dict = field(default_factory=dict)

    def validate(self) -> list[str]:
        """返回错误列表，空列表表示通过。"""
        errors: list[str] = []
        if self.view not in ("qa", "summary", "detail"):
            errors.append(f"非法视图类型: {self.view}")
        if not self.card_id:
            errors.append("card_id 不能为空")
        expected_prefix = f"{self.card_id}#{self.view}"
        if not self.vector_id.startswith(expected_prefix):
            errors.append(
                f"vector_id 前缀不符: {self.vector_id}（应以 {expected_prefix} 开头）"
            )
        if not self.text.strip():
            errors.append("视图文本为空")
        return errors

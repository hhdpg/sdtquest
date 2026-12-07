"""运行指标的中文释义与健康判定。

看板把 /metrics 的原始序列（sdt_retrieval_total{outcome="empty"} ...）翻译成
人能读懂的卡片：中文名、含义、当前值、是否异常。

为什么单独定义：
    指标名是 Prometheus 约定（英文 + 标签），运营看不懂；把「解释 + 阈值」
    集中在一处，看板只负责渲染，改文案/阈值不碰逻辑。
"""

from __future__ import annotations

# 指标分组：每组一张卡区块
GROUPS: dict[str, str] = {
    "index": "索引健康",
    "retrieval": "检索链路",
    "qa": "问答质量",
    "rerank": "精排（rerank）",
    "infra": "基础设施",
}

# 指标释义：name → {group, 中文名, 含义, 正常值说明}
# 计数类指标的「当前值」是进程启动以来累计；看趋势比看绝对值更有意义。
METRIC_DEFS: dict[str, dict] = {
    # ── 索引 ──
    "sdt_index_cards": {
        "group": "index", "label": "卡片总数",
        "desc": "知识库当前有多少张卡片（按 provider 分）",
        "expect": "等于 data/cards 下 yaml 数量",
    },
    "sdt_index_vectors": {
        "group": "index", "label": "索引向量数",
        "desc": "向量库里有多少条向量（每卡拆 qa/summary/detail 多视图）",
        "expect": "约为卡片数的 3 倍；为 0 表示该 provider 未建索引",
    },
    "sdt_index_consistent": {
        "group": "index", "label": "索引一致性",
        "desc": "索引是否与当前卡片内容一致（1=一致，0=需重建）",
        "expect": "1 正常；0 说明改了卡没重建，会答旧口径",
    },
    # ── 检索 ──
    "sdt_retrieval_total": {
        "group": "retrieval", "label": "检索结果分布",
        "desc": "检索确认/未确认/空/异常的次数（按 outcome 分）",
        "expect": "confirmed 占大头正常；empty/error 持续升高要查",
    },
    "sdt_retrieval_seconds": {
        "group": "retrieval", "label": "检索耗时 p95",
        "desc": "一次检索的 95 分位耗时",
        "expect": "通常 < 0.5s；持续 > 2s 说明索引/embedding 变慢",
    },
    # ── 问答 ──
    "sdt_qa_answers_total": {
        "group": "qa", "label": "问答状态分布",
        "desc": "success/no_match/error 各多少次",
        "expect": "success 占大头；error 应该很少",
    },
    "sdt_qa_no_match_total": {
        "group": "qa", "label": "未命中分型",
        "desc": "没答上来的原因：gap=真缺知识 / refusal=命中却拒答 / low_relevance=候选不准",
        "expect": "gap 高=该补卡；refusal 高=提示词误伤",
    },
    "sdt_qa_seconds": {
        "group": "qa", "label": "问答耗时 p95",
        "desc": "从收到问题到生成回答的 95 分位总耗时（含 LLM）",
        "expect": "数秒正常；持续 > 30s 要查 LLM",
    },
    # ── 精排 ──
    "sdt_rerank_total": {
        "group": "rerank", "label": "精排结果",
        "desc": "ok=精排正常 / fallback=回退规则 / error=失败",
        "expect": "fallback/error 持续出现说明模型挂了或超时",
    },
    "sdt_rerank_seconds": {
        "group": "rerank", "label": "精排耗时 p95",
        "desc": "cross-encoder 打分耗时；off 模式应为 0",
        "expect": "CPU 上约 0.8s；off 模式不产生",
    },
    # ── 基础设施 ──
    "sdt_llm_errors_total": {
        "group": "infra", "label": "LLM 错误次数",
        "desc": "生成阶段/服务调用失败（按 stage 分）",
        "expect": "偶发正常；5 分钟超 20 次要告警",
    },
    "sdt_llm_degraded_total": {
        "group": "infra", "label": "LLM 降级次数",
        "desc": "模型不可用时回退为「直接返回检索卡原文」的次数",
        "expect": "应为 0；持续出现说明模型长期不可用",
    },
    "sdt_redis_fallback_total": {
        "group": "infra", "label": "Redis 回退次数",
        "desc": "Redis 不可用回退进程内存的次数（多副本下会丢会话/去重）",
        "expect": "应为 0；> 0 且启用 Redis 时说明集群有问题",
    },
    "sdt_bot_queue_dropped_total": {
        "group": "infra", "label": "消息队列丢弃",
        "desc": "高并发下队列满/未就绪被丢弃的消息数",
        "expect": "应为 0；持续丢说明要扩 worker 或队列",
    },
}


def explain(name: str) -> dict | None:
    """
    取某指标的释义（按前缀匹配，兼容带标签/后缀的序列名）。

    Args:
        name: 指标原始名（可能含 _sum/_count/_bucket 或标签）

    Returns:
        METRIC_DEFS 中的定义；未知指标返回 None
    """
    base = name
    for suffix in ("_bucket", "_sum", "_count"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    for key, meta in METRIC_DEFS.items():
        if base == key or base.startswith(key):
            return meta
    return None
